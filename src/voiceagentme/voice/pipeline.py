"""One live conversation: audio in -> VAD -> speech-to-text -> Claude -> text-to-speech -> audio out.

Every channel (Twilio, the audio bridge) builds a Pipecat transport for its connection
and hands it to `run_call`. Everything after that is the same for all channels.

    transport.input()      audio from the phone line / bridge
    stt                    Deepgram streaming transcription
    user aggregator        Silero VAD decides when the other side's turn is over
    RetrievalInjector      (retrieval mode) adds matching excerpts of your notes
    llm                    Claude, with the cached persona prompt and tools
    tts                    your voice (Cartesia / ElevenLabs)
    transport.output()     audio back out; handles barge-in
    assistant aggregator   records what was actually said into the context

The pipeline doesn't know what kind of conversation it's running, or any tool by name:

  - The session's conversation type says how to listen (agent/conversations/), and
    turns.py turns that into the turn settings and any extra stages (a group chat adds
    its overheard log and quiet filter there).
  - Tools run through `session.run_tool`, the same call the text chat makes, and this
    module only acts on the outcome: pass the result back, say a line, end the conversation.
"""

from __future__ import annotations

import asyncio
import random

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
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
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from ..agent.session import CallSession, transcript_from_messages
from ..agent.tools import Tool, ToolOutcome
from ..logs import PREWARMING
from .groupchat import VoiceChatControls, last_utterance
from .services import make_llm, make_stt, make_tts
from .turns import turn_taking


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


def tools_schema(session: CallSession) -> ToolsSchema:
    """The session's tools in Pipecat's form, each wired to the one shared handler."""
    return ToolsSchema(
        standard_tools=[
            FunctionSchema(
                name=tool.name,
                description=tool.description,
                properties=tool.properties,
                required=list(tool.required),
                handler=tool_handler(session, tool),
            )
            for tool in session.tools
        ]
    )


def tool_handler(session: CallSession, tool: Tool):
    """What Pipecat calls when the model uses `tool`. The same for every tool: run it
    through the session, then act on the outcome."""

    async def handle(params: FunctionCallParams) -> None:
        outcome = await session.run_tool(tool.name, dict(params.arguments))
        await apply_outcome(params, outcome, reason=tool.name)

    return handle


async def apply_outcome(params: FunctionCallParams, outcome: ToolOutcome, *, reason: str) -> None:
    """Carry out a tool's outcome on a live conversation."""
    if outcome.is_error:
        # The model reads the reason and recovers (asks again, offers a message instead).
        await params.result_callback({"error": outcome.result})
        return
    if outcome.ends_conversation:
        # Nothing more for the model to say. Frames go downstream in order: the last line
        # is spoken, then the worker ends once everything ahead of it has played out.
        await params.result_callback(outcome.result, properties=FunctionCallResultProperties(run_llm=False))
        if outcome.say:
            await params.llm.push_frame(TTSSpeakFrame(outcome.say))
        await params.llm.push_frame(EndWorkerFrame(reason=reason))
        return
    if outcome.say:
        await params.llm.push_frame(TTSSpeakFrame(outcome.say))
    await params.result_callback(outcome.result)


async def run_call(
    transport: BaseTransport,
    session: CallSession,
    *,
    audio_in_sample_rate: int,
    audio_out_sample_rate: int,
    controls: VoiceChatControls | None = None,
) -> None:
    """Run one conversation over `transport` until it ends, then write it up.

    `controls` is for a client that belongs to the owner (the desktop app): switches it
    can flip while the conversation runs.
    """
    settings = session.settings
    listening = session.kind.listening(settings)
    turns = turn_taking(listening, controls=controls, quiet_marker=session.kind.quiet_marker)

    stt = make_stt(settings.voice.stt, **turns.stt_options())
    tts = make_tts(settings.voice.tts)
    llm = make_llm(settings, session.system_prompt)
    tools = tools_schema(session)

    # --- pipeline ------------------------------------------------------------------------

    # The call context is the first message; the greeting is appended when it's spoken.
    context = LLMContext(messages=[{"role": "user", "content": session.call_context}], tools=tools)
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context, user_params=turns.user_params())

    processors: list[FrameProcessor] = [
        transport.input(),
        stt,
        *turns.before_aggregator(),
        user_aggregator,
        *turns.before_llm(),
    ]
    if session.mode == "retrieval" and settings.knowledge.auto_retrieve:
        processors.append(RetrievalInjector(session))
    processors += [llm, *turns.after_llm(), tts, transport.output(), assistant_aggregator]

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
        # Fill the pause while a slow tool runs and the model writes its answer.
        names = [fc.function_name for fc in function_calls]
        if fillers and any(session.has_tool(name) and session.tool(name).filler for name in names):
            await service.push_frame(TTSSpeakFrame(random.choice(fillers), append_to_context=False))

    async def time_limit():
        await asyncio.sleep(listening.max_minutes * 60)
        session.outcome = "ended at the call time limit"
        await worker.queue_frames([TTSSpeakFrame("Hey, I've got to run. Talk to you later!"), EndWorkerFrame(reason="time_limit")])

    limiter = asyncio.create_task(time_limit()) if listening.max_minutes else None
    try:
        await runner.run()
    finally:
        if limiter:
            limiter.cancel()
        # The session keeps or drops the transcript as its conversation type says.
        session.finish(transcript_from_messages(_plain(context.get_messages())))
        if session.notifier and session.worth_recording:
            try:
                await asyncio.to_thread(session.notifier.call_finished, session)
            except Exception as e:
                logger.exception(f"Couldn't write the record for call {session.id}: {e}")


_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    """Run a coroutine in the background, keeping a reference so it isn't garbage-collected."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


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
