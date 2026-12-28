"""Screen-only keyboard and mouse policy for a private graphical client."""

import asyncio
import base64
import json
import os
import time

import httpx

from .adventuring import ADVENTURING_GOAL
from .vision_buttons import capture, send

# Only these single keys can be sent to the dedicated client. The fixture checks
# each command against the installed client's default bindings on a new account.
CONTROLS = {
    # button name: (key, client binding, description, press duration in ms)
    "tab": ("TAB", "TARGETNEARESTENEMY", "Target nearest enemy", 65),
    "escape": ("ESCAPE", "TOGGLEGAMEMENU", "Close panel or open menu", 65),
    "forward": ("W", "MOVEFORWARD", "Forward 8 yd", 1100),
    "back": ("S", "MOVEBACKWARD", "Back 3 yd", 700),
    "left": ("A", "TURNLEFT", "Turn left 40 degrees", 220),
    "right": ("D", "TURNRIGHT", "Turn right 40 degrees", 220),
    "sidestep_left": ("Q", "STRAFELEFT", "Strafe left 4 yd", 600),
    "sidestep_right": ("E", "STRAFERIGHT", "Strafe right 4 yd", 600),
    "step": ("W", "MOVEFORWARD", "Forward 2 yd", 320),
    "slight_left": ("A", "TURNLEFT", "Turn left 12 degrees", 65),
    "slight_right": ("D", "TURNRIGHT", "Turn right 12 degrees", 65),
    "jump": ("SPACE", "JUMP", "Jump", 65),
    "sit": ("X", "SITORSTAND", "Sit or stand", 65),
    "quest_log": ("L", "TOGGLEQUESTLOG", "Quest log", 65),
    "map": ("M", "TOGGLEWORLDMAP", "World map", 65),
    "character": ("C", "TOGGLECHARACTER0", "Character sheet", 65),
    "spellbook": ("P", "TOGGLESPELLBOOK", "Spellbook", 65),
    "talents": ("N", "TOGGLETALENTS", "Talents", 65),
    "nameplates": ("V", "NAMEPLATES", "Enemy nameplates", 65),
    "bags": ("B", "TOGGLEBACKPACK", "Backpack", 65),
    "attack": ("T", "ATTACKTARGET", "Attack target", 65),
    "last_hostile": ("G", "TARGETLASTHOSTILE", "Select last hostile", 65),
    "self": ("F1", "TARGETSELF", "Target self", 65),
    **{
        key: (key, f"ACTIONBUTTON{i}", f"Action bar slot {i}", 65)
        for i, key in enumerate("1234567890-=", 1)
    },
}
SPECIAL_KEYS = {"TAB": 9, "ESCAPE": 27, "SPACE": 32, "F1": 112, "-": 189, "=": 187}
BUTTONS = {
    name: (SPECIAL_KEYS[key] if key in SPECIAL_KEYS else ord(key), duration)
    for name, (key, _, _, duration) in CONTROLS.items()
}
BUTTONS["wait"] = None
LABELS = {name: (key, label) for name, (key, _, label, _) in CONTROLS.items()}
LABELS["wait"] = ("—", "Wait")
MOUSE = {"right_click": "RMB", "left_click": "LMB", "hover": "Move"}
SCHEMA = {
    "type": "object",
    "properties": {
        "confirmed_outcomes": {"type": "string", "minLength": 1, "maxLength": 180},
        "current_intent": {"type": "string", "minLength": 1, "maxLength": 110},
        "button": {"type": "string", "enum": [*BUTTONS, *MOUSE]},
        "x": {"type": "integer", "minimum": 0, "maximum": 1000},
        "y": {"type": "integer", "minimum": 0, "maximum": 1000},
    },
    "required": ["confirmed_outcomes", "current_intent", "button", "x", "y"],
    "additionalProperties": False,
}
TASK = """{goal}

Choose your own next action in World of Warcraft.
The images are chronological. Act on the last one. Check what actually changed. If a
control has no effect, reassess the aim, distance and approach. Choose one input.
Quick reference
• Your portrait is at the far upper left. The adjacent portrait and level are the
  selected target, who can be far away or off screen.
• Yellow ! above a character means a quest is available. Yellow ? means ready to
  turn in. Green names are friendly. Red names are hostile. Yellow names are neutral.
• Priced items and Merchant / Buyback tabs are a shop. Neither tab opens quests.
  A direct shop response alone shows no quest offer. A quest needs its own entry.
• {interact}
  left_click selects a unit or presses a UI button or dialogue entry. It never moves you.
  hover for tooltip.
  Aim x,y on a 0–1000 scale in each dimension from top left (0,0) to bottom right
  (1000,1000). Center is (500,500). Use 0,0 for keyboard actions.
• Keyboard controls (button value, bound key, effect). Distances are approximate.
{keys}
• 1 2 3 4 5 6 7 8 9 0 - = activate action bar slots 1–12 in that order.
  Check icons or hover for the current ability. wait lets ongoing actions finish.
Update both notes in under 15 words each before choosing an input. They replace the old notes.
confirmed_outcomes — Keep relevant results of actual interactions, including failures
and who you checked, even after closing a panel. Correct mistakes. Never record an
expected result or a guessed icon as fact. Write "None yet" if nothing is confirmed.
current_intent — What will you accomplish next? If an interaction didn’t offer what
you wanted, explore a different lead unless something changed. Avoid repeating
ineffective inputs. Choose one input that serves this intent."""


def resolve_input(choice):
    """Map model coordinates to the captured client area, never to desktop coordinates."""
    button = choice["button"]
    if button in MOUSE:
        x, y = choice["x"], choice["y"]
        if any(type(v) is not int or not 0 <= v <= 1000 for v in (x, y)):
            raise ValueError("Invalid normalized pointer position")
        px, py = round(x * 799 / 1000), round(y * 599 / 1000)
        return (
            f"mouse {button} {px} {py}",
            f"{button}({x},{y})",
            MOUSE[button],
            f"{'Hover' if button == 'hover' else 'Click'} {px}, {py}",
        )
    key = BUTTONS[button]
    return (f"button {key[0]} {key[1]}" if key else None, button, *LABELS[button])


def instructions(click_to_move):
    return TASK.format(
        goal=ADVENTURING_GOAL,
        keys="\n".join(
            f"  {name} [{key}] {label}"
            for name, (key, binding, label, _) in CONTROLS.items()
            if not binding.startswith("ACTIONBUTTON")
        ),
        interact=(
            "Click-to-move is ON. right_click a character's body to walk up and interact "
            "or right_click the ground to walk there. Allow travel to finish."
            if click_to_move
            else "right_click a nearby character's body to interact. Walk into talking range first."
        ),
    )


def decision_prompt(task, memory, inputs):
    prompt = task
    if memory:
        prompt += "\nYour last notes (revise from screen evidence): " + json.dumps(memory)
    if inputs:
        prompt += "\nRecent inputs, oldest first: " + json.dumps(inputs)
    return prompt


async def trial(process, output, broadcast, click_to_move=False):
    history = []
    memory = {}
    task = instructions(click_to_move)
    (output / "instructions.txt").write_text(task)
    images = []
    model = os.getenv("WOWSWARM_BUTTON_MODEL", "qwen3.5:9b-q4_K_M")
    name = (output / "character").read_text().strip()
    count = int(os.getenv("WOWSWARM_BUTTON_FRAMES", "1"))
    if count not in (1, 2, 3):
        raise ValueError("Expected one to three frames")
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:11434", timeout=90, trust_env=False
    ) as client:

        async def report(phase, **fields):
            if broadcast:
                try:
                    response = await client.post(
                        "http://127.0.0.1:8091/api/vision-player",
                        json=dict(name=name, model=model, phase=phase, **fields),
                        timeout=0.5,
                    )
                    response.raise_for_status()
                except httpx.HTTPError as exc:
                    print("Vision overlay unavailable", type(exc).__name__, flush=True)

        try:
            # Let the broadcast relay come up before the first autonomous move.
            if broadcast and (output / "hold").exists():
                async with asyncio.timeout(120):
                    while (output / "hold").exists() and not (output / "stop").exists():
                        await report("reading", turn=1)
                        await asyncio.sleep(1)
            for i in range(int(os.getenv("WOWSWARM_BUTTON_STEPS", "120"))):
                if (output / "stop").exists():
                    break
                # Keep pre-action snapshots so the model can see what changed after a key.
                frame = await capture(process)
                (output / f"{i:03}.png").write_bytes(frame)
                images = [*images, base64.b64encode(frame).decode()][-count:]
                prompt = decision_prompt(task, memory, history[-6:])
                await report("reading", turn=i + 1)
                start = time.monotonic()
                result = (
                    (
                        await client.post(
                            "/api/chat",
                            json=dict(
                                model=model,
                                stream=False,
                                think=False,
                                format=SCHEMA,
                                options={"temperature": 0.35, "num_ctx": 4096, "num_predict": 200},
                                messages=[dict(role="user", content=prompt, images=images)],
                            ),
                        )
                    )
                    .raise_for_status()
                    .json()
                )
                choice = json.loads(result["message"]["content"])
                elapsed = round(time.monotonic() - start, 3)
                command, description, label, action = resolve_input(choice)
                if (output / "stop").exists():
                    break
                if command:
                    await send(process, command)
                history.append(description)
                memory = {k: choice[k] for k in ("confirmed_outcomes", "current_intent")}
                row = dict(frame=i, frames=len(images), model=model, seconds=elapsed, **choice)
                with (output / "calls.jsonl").open("a") as f:
                    print(json.dumps(row), file=f)
                print(row, flush=True)
                await report(
                    "sent" if command else "wait",
                    turn=i + 1,
                    key=label,
                    action=action,
                    ms=round(elapsed * 1000),
                    observation=memory["confirmed_outcomes"],
                    reason=memory["current_intent"],
                )
                await asyncio.sleep(
                    2.3 if click_to_move and choice["button"] == "right_click" else 1.2
                )
        finally:
            await report("offline")
    assert history
