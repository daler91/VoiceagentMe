"""One live call: audio in -> VAD -> speech-to-text -> Claude -> text-to-speech -> audio out.

Every channel (Twilio, the audio bridge) builds a Pipecat transport for its connection
and hands it to `run_call`. Everything after that is the same for all channels.

    transport.input()      caller audio from the phone line / bridge
    stt                    Deepgram streaming transcription
    user aggregator        Silero VAD decides when the caller's turn is over
    RetrievalInjector      (retrieval mode) adds matching excerpts of your notes
    llm                    Claude, with the cached persona prompt and tools
    tts                    your voice (Cartesia / ElevenLabs)
    transport.output()     audio back to the caller; handles barge-in
    assistant aggregator   records what was actually said into the context

Group voice chats (desktop mode) add a few stages from groupchat.py: the agent only wakes
on your name, keeps an overheard log for context, and can choose to stay [quiet].
"""

from __future__ import annotations

import asyncio
import random

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    EndWorkerFrame,
    Frame,
    FunctionCallResultProperties,
    LLMContextFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.user_start.wake_phrase_user_turn_start_strategy import (
    WakePhraseUserTurnStartStrategy,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from ..agent.notify import Notifier
from ..agent.session import CallSession, ToolError, transcript_from_messages
from ..config import Settings
from ..logs import PREWARMING
from .groupchat import (
    ChatGate,
    Overheard,
    OverheardLog,
    QuietFilter,
    VoiceChatOptions,
    last_utterance,
)
from .services import make_llm, make_stt, make_tts


class RetrievalInjector(FrameProcessor):
    """In retrieval mode, adds excerpts of your notes that match the caller's last words.

    Sits between the user aggregator and the LLM. Searching is local and takes a
    millisecond, so this saves the model a tool round trip on most turns.
    """

    def __init__(self, session: CallSession):
        super().__init__()
        self._session = session

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
            utterance = last_utterance(frame.context.get_messages())
            if utterance and (note := self._session.retrieval_note(utterance)):
                frame.context.add_message({"role": "user", "content": note})
        await self.push_frame(frame, direction)


class CallTools:
    """Tool handlers for one call. Each acts through the session, then speaks or hangs up.

    A bad argument goes back to the model as an error result, so it can correct itself.
    """

    def __init__(self, session: CallSession, notifier: Notifier):
        self.session = session
        self.notifier = notifier

    def handlers(self) -> dict:
        return {
            "lookup_about_me": self.lookup_about_me,
            "take_message": self.take_message,
            "end_call": self.end_call,
            "transfer_call": self.transfer_call,
            "check_calendar": self.check_calendar,
            "verify_code_word": self.verify_code_word,
        }

    async def lookup_about_me(self, params: FunctionCallParams):
        try:
            query = self.session.tool("lookup_about_me").validate(dict(params.arguments))["query"]
            await params.result_callback(self.session.lookup(query))
        except (ValueError, ToolError) as e:
            await params.result_callback({"error": str(e)})

    async def take_message(self, params: FunctionCallParams):
        try:
            message = self.session.take_message(dict(params.arguments))
        except (ValueError, ToolError) as e:
            await params.result_callback({"error": str(e)})
            return
        if message.urgency == "urgent":
            _spawn(asyncio.to_thread(self.notifier.urgent_message, self.session, message))
        await params.result_callback({"saved": True, "next": "Briefly confirm to the caller that you've got it."})

    async def end_call(self, params: FunctionCallParams):
        try:
            goodbye = self.session.end(dict(params.arguments))
        except (ValueError, ToolError) as e:
            await params.result_callback({"error": str(e)})
            return
        await params.result_callback({"ok": True}, properties=FunctionCallResultProperties(run_llm=False))
        await _say_then_end(params, goodbye, reason="end_call")

    async def transfer_call(self, params: FunctionCallParams):
        try:
            line = self.session.transfer(dict(params.arguments))
        except (ValueError, ToolError) as e:
            await params.result_callback({"error": str(e)})
            return
        await params.result_callback(
            {"ok": True, "status": "transferring"}, properties=FunctionCallResultProperties(run_llm=False)
        )
        # The channel reads session.transfer_to once the stream closes and connects the call.
        await _say_then_end(params, line, reason="transfer")

    async def check_calendar(self, params: FunctionCallParams):
        await self._answer(params, self.session.check_calendar)

    async def verify_code_word(self, params: FunctionCallParams):
        await self._answer(params, self.session.verify_code_word)

    async def _answer(self, params: FunctionCallParams, action) -> None:
        try:
            await params.result_callback(action(dict(params.arguments)))
        except (ValueError, ToolError) as e:
            await params.result_callback({"error": str(e)})


async def run_call(
    transport: BaseTransport,
    session: CallSession,
    settings: Settings,
    notifier: Notifier,
    *,
    audio_in_sample_rate: int,
    audio_out_sample_rate: int,
    voice_chat: VoiceChatOptions | None = None,
) -> None:
    if voice_chat:
        stt = make_stt(settings.voice.stt, keyterms=voice_chat.names, label_speakers=settings.voice_chat.label_speakers)
    else:
        stt = make_stt(settings.voice.stt)
    tts = make_tts(settings.voice.tts)
    llm = make_llm(settings, session.system_prompt)

    handlers = CallTools(session, notifier).handlers()
    tools = ToolsSchema(
        standard_tools=[
            FunctionSchema(
                name=spec.name,
                description=spec.description,
                properties=spec.properties,
                required=list(spec.required),
                handler=handlers[spec.name],
            )
            for spec in session.tools
        ]
    )

    # --- pipeline ------------------------------------------------------------------------

    # The call context is the first message; the greeting is appended when it's spoken.
    context = LLMContext(messages=[{"role": "user", "content": session.call_context}], tools=tools)
    if voice_chat:
        # Only your name starts a turn (then follow-ups, for a while), and there's no
        # "are you still there?": silence in a group chat is normal.
        user_params = LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(),
            user_idle_timeout=0,
            user_turn_strategies=UserTurnStrategies(
                start=[WakePhraseUserTurnStartStrategy(phrases=voice_chat.names, timeout=voice_chat.follow_up_seconds)]
            ),
        )
    else:
        user_params = LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer(), user_idle_timeout=settings.voice.idle_seconds)
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context, user_params=user_params)

    overheard = Overheard()
    processors: list[FrameProcessor] = [transport.input(), stt]
    if voice_chat:
        processors.append(OverheardLog(overheard))
    processors.append(user_aggregator)
    if voice_chat:
        processors.append(ChatGate(overheard, voice_chat.controls, max_messages=voice_chat.max_messages))
    if session.mode == "retrieval" and settings.knowledge.auto_retrieve:
        processors.append(RetrievalInjector(session))
    processors.append(llm)
    if voice_chat:
        processors.append(QuietFilter())
    processors += [tts, transport.output(), assistant_aggregator]

    worker = PipelineWorker(
        Pipeline(processors),
        params=PipelineParams(
            audio_in_sample_rate=audio_in_sample_rate,
            audio_out_sample_rate=audio_out_sample_rate,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    # --- events --------------------------------------------------------------------------

    @transport.event_handler("on_client_connected")
    async def on_client_connected(_transport, _client):
        logger.info(f"Call {session.id}: {session.caller.display} [{session.caller.tier.value}, {session.mode} mode]")
        if session.greeting:
            await worker.queue_frames([TTSSpeakFrame(session.greeting)])
        if settings.llm.prewarm:
            _spawn(_prewarm(llm, session, tools))

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(_transport, _client):
        await runner.cancel()

    idle_prompts = 0

    @user_aggregator.event_handler("on_user_turn_started")
    async def on_user_turn_started(_aggregator, _strategy):
        nonlocal idle_prompts
        idle_prompts = 0

    @user_aggregator.event_handler("on_user_turn_idle")
    async def on_user_turn_idle(_aggregator):
        nonlocal idle_prompts
        idle_prompts += 1
        if idle_prompts == 1:
            await worker.queue_frames([TTSSpeakFrame("Hello? Are you still there?")])
        else:
            session.outcome = "ended after the caller went quiet"
            await worker.queue_frames([TTSSpeakFrame("Okay, I'll let you go. Talk soon!"), EndWorkerFrame(reason="idle")])

    fillers = settings.voice.thinking_fillers

    @llm.event_handler("on_function_calls_started")
    async def on_function_calls_started(service, function_calls):
        # Fill the pause while a lookup runs and the model writes its answer.
        if fillers and any(fc.function_name == "lookup_about_me" for fc in function_calls):
            await service.push_frame(TTSSpeakFrame(random.choice(fillers), append_to_context=False))

    async def time_limit():
        await asyncio.sleep(settings.voice.max_call_minutes * 60)
        session.outcome = "ended at the call time limit"
        await worker.queue_frames([TTSSpeakFrame("Hey, I've got to run. Talk to you later!"), EndWorkerFrame(reason="time_limit")])

    # A call has a time limit; a voice chat you're sitting in doesn't.
    limiter = None if voice_chat else asyncio.create_task(time_limit())
    try:
        await runner.run()
    finally:
        if limiter:
            limiter.cancel()
        session.finish(transcript_from_messages(_plain(context.get_messages())))
        if voice_chat and not settings.voice_chat.save_transcripts:
            session.transcript = []  # your friends' conversation isn't kept...
        if not (voice_chat and not session.transcript and not session.messages):  # ...unless a message was taken
            try:
                await asyncio.to_thread(notifier.call_finished, session)
            except Exception as e:
                logger.exception(f"Couldn't write the record for call {session.id}: {e}")


_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    """Run a coroutine in the background, keeping a reference so it isn't garbage-collected."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _say_then_end(params: FunctionCallParams, line: str, *, reason: str) -> None:
    # Frames pushed downstream in order: the line is spoken, then the worker ends
    # gracefully once everything ahead of the EndWorkerFrame has played out.
    await params.llm.push_frame(TTSSpeakFrame(line))
    await params.llm.push_frame(EndWorkerFrame(reason=reason))


async def _prewarm(llm, session: CallSession, tools: ToolsSchema) -> None:
    """Write the persona prompt into the prompt cache while the greeting plays.

    A zero-token request with the same tools, system prompt, and model settings as the
    real ones. By the time the caller finishes their first sentence, the first real
    request reads the (possibly large) prompt from the cache instead of processing it cold.
    """
    token = PREWARMING.set(True)
    try:
        warm_context = LLMContext(messages=[{"role": "user", "content": session.call_context}], tools=tools)
        await llm.run_inference(warm_context, max_tokens=0)
    except Exception as e:
        logger.debug(f"Prompt cache pre-warm skipped: {e}")
    finally:
        PREWARMING.reset(token)


def _plain(messages: list) -> list[dict]:
    return [m for m in messages if isinstance(m, dict)]
