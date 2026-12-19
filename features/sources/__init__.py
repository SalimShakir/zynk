"""External activity sources for the feature plane (M5).

A *source* is something outside Zynk that Zynk watches, read-only, and
turns into feature events. Each source is its own module here, and each
one publishes through the feature bus under a capability, so the phone
that receives the event is the phone the owner trusted with it.

The sources share one shape:

  * **Read-only.** A source observes. It never writes to the thing it
    watches, never prompts it and never changes its state.
  * **Event-driven.** A source learns that something happened from a
    push - a stream, not a poll. There is no timer asking "has anything
    changed?".
  * **Dormant by default.** A source runs only while a connected phone
    holds the capability that asks for its events. With nobody waiting
    there is no thread and no connection.
  * **Quiet about content.** A source reports the *shape* of what
    happened - an id, a kind, a project name - and never the content
    that came with it.
"""
