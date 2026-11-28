"""VoiceagentMe: a voice agent that answers your calls as you.

The package is split into four layers, each depending only on the ones below it:

    channels/   how a call arrives (Twilio phone, the audio bridge for Discord/browser)
    voice/      real-time audio: VAD -> speech-to-text -> Claude -> text-to-speech (Pipecat)
    agent/      who is calling, what they may hear, the persona prompt, tools, call records
    knowledge/  your context documents: parsing, privacy tiers, retrieval, distilled profiles

`knowledge` and `agent` have no real-time dependencies, so you can test your persona in a
terminal (`voiceagentme chat`) before wiring up any phone or Discord account.
"""

__version__ = "0.1.0"
