"""How calls arrive: Twilio phone calls and the generic audio bridge. Needs the `voice` extra.

To connect a new voice system, either:
  - have it speak the bridge protocol (bridge.py) - usually the easiest, see docs/adding-a-channel.md
  - or add a channel module like twilio.py that builds a Pipecat transport and calls run_call().
"""
