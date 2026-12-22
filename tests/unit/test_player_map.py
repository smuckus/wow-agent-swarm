import io
import json
from zipfile import ZipFile

from PIL import Image

from wowswarm.perception.player_map import compose_player_map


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
        bundle.writestr("layers.json", json.dumps([
            {"flags": [20], "tiles": [["west.png", 0, 0]]},
            {"flags": [21], "tiles": [["east.png", 3, 0]]},
        ]))

    unexplored = compose_player_map(path, set())
    discovered_west = compose_player_map(path, {20})
    assert discovered_west.getpixel((0, 0)) == (0, 128, 0, 255)
    assert discovered_west.getpixel((4, 0)) == unexplored.getpixel((4, 0))
    assert compose_player_map(path, {20, 21}).getpixel((4, 0)) == (0, 0, 255, 255)
