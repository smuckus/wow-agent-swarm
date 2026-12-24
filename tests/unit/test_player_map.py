import base64
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

from PIL import Image

from wowswarm.perception.player_map import compose_player_map, player_map_inputs


def test_native_base_survives_until_each_overlay_is_discovered(tmp_path):
    path = tmp_path / "player-map.zip"

    def png(size, color):
        output = io.BytesIO()
        Image.new("RGBA", size, color).save(output, "PNG")
        return output.getvalue()

    with ZipFile(path, "w") as bundle:
        bundle.writestr("base.png", png((5, 3), "tan"))
        bundle.writestr("west.png", png((2, 3), "green"))
        bundle.writestr("east.png", png((2, 3), "blue"))
        bundle.writestr(
            "layers.json",
            json.dumps(
                [
                    {"flags": [20], "tiles": [["west.png", 0, 0]]},
                    {"flags": [21], "tiles": [["east.png", 3, 0]]},
                ]
            ),
        )

    unexplored = compose_player_map(path, set())
    discovered_west = compose_player_map(path, {20})
    assert discovered_west.getpixel((0, 0)) == (0, 128, 0, 255)
    assert discovered_west.getpixel((4, 0)) == unexplored.getpixel((4, 0))
    assert compose_player_map(path, {20, 21}).getpixel((4, 0)) == (0, 0, 255, 255)


def test_vision_gets_full_zone_art_with_only_discovered_layers(tmp_path, monkeypatch):
    def png(size, color):
        output = io.BytesIO()
        Image.new("RGBA", size, color).save(output, "PNG")
        return output.getvalue()

    frame = SimpleNamespace(top=1000, bottom=-1000, left=1500, right=-1500)
    lookup = SimpleNamespace(frames={(1, 14): frame, (1, 0): frame})
    monkeypatch.setattr("wowswarm.perception.player_map._lookup", lambda _: lookup)
    monkeypatch.setattr("wowswarm.perception.player_map._art_dir", lambda _: tmp_path)
    for area in (14, 0):
        with ZipFile(tmp_path / f"1-{area}.player-map.zip", "w") as bundle:
            bundle.writestr("base.png", png((1002, 668), (160, 120, 90)))
            bundle.writestr("west.png", png((200, 668), (0, 128, 0)))
            bundle.writestr("east.png", png((200, 668), (0, 0, 255)))
            bundle.writestr(
                "layers.json",
                json.dumps(
                    [
                        {"flags": [20], "tiles": [["west.png", 0, 0]]},
                        {"flags": [21], "tiles": [["east.png", 802, 0]]},
                    ]
                ),
            )

    character = {"map_id": 1, "location": {"zone_id": 14}, "position": {"x": 0, "y": 0}}
    inputs = player_map_inputs(
        character,
        [20],
        (0, 0),
        [{"north": 80, "west": 0, "number": 1}],
        [(80, 700)],
        roads=(((80, 0), (80, 900)),),
    )
    assert [bounds["image"] for bounds, _ in inputs] == ["local", "zone", "continent"]
    assert inputs[0][0]["north_top_yards"] == 200
    assert inputs[1][0]["north_top_yards"] == 1000

    def magenta(pixel):
        red, green, blue = pixel
        return red > 130 and green < 85 and blue > 100

    with Image.open(io.BytesIO(base64.b64decode(inputs[0][1].split(",", 1)[1]))) as local:
        assert any(magenta(local.getpixel((x, 144))) for x in range(195, 221))

    with Image.open(io.BytesIO(base64.b64decode(inputs[1][1].split(",", 1)[1]))) as zone:
        assert zone.size == (1002, 668)
        assert zone.getpixel((100, 300))[1] > 120 and zone.getpixel((100, 300))[0] < 10
        assert zone.getpixel((900, 300))[0] > 150 and zone.getpixel((900, 300))[2] < 100
        assert magenta(zone.getpixel((493, 307)))  # Visible near the player.
        assert magenta(zone.getpixel((267, 307)))  # Recalled on recorded ground.
        assert not magenta(zone.getpixel((367, 307)))  # Unknown part of the same segment.
