"""Speech output as a tool (workflows and the AI can talk)."""
from __future__ import annotations

from ..permissions import Tier
from . import Ctx, Result, ToolError, tool


@tool("speak", "Say text aloud in JARVIS's voice.", Tier.REVERSIBLE, group="control", timeout=120,
      params={"text": {"type": "string", "maxLength": 1500}}, required=["text"])
def speak(ctx: Ctx, text: str) -> Result:
    v = ctx.rt.voice
    if not v.say(text, force=True):
        raise ToolError(v.last_error or "speech could not start", "external")
    while v.speaking():
        if ctx.cancel.wait(0.2):
            v.stop_speaking()                      # interruption: stop talking immediately
            raise ToolError("cancelled", "cancelled")
    code = v._say.returncode if v._say else 0
    if code not in (0, None):
        raise ToolError("the speech process failed", "external")
    return Result({"spoken_chars": len(text)}, verified=True, evidence="speech process finished normally")
