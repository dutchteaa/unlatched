"""Make the pictures of the main page again: `uv run python site/hallway/render.py`.

Takes about a quarter of an hour, because the light is calculated without a graphics card. Give
names to make only some of them, such as `render.py d6 big`.
"""

import base64
import os
import subprocess
import sys
from pathlib import Path

# From left to right and from bottom to top, in metres. The door is 1 metre wide, in the middle.
DOOR = [-2.5, 2.5, -1.1, 2.9]
# Name: angle of the door, closed door in blue light (1) or only the light of the room (0), width,
# height, part of the wall, samples per pixel. You only see d1 to d5 for
# a moment, so they get fewer.
PICTURES = {
    "base": [0, 1, 960, 768, DOOR, 96],
    "d6": [78, 0, 960, 768, DOOR, 220],
    "d5": [60, 0, 960, 768, DOOR, 40],
    "d4": [44, 0, 960, 768, DOOR, 40],
    "d3": [30, 0, 960, 768, DOOR, 40],
    "d2": [18, 0, 960, 768, DOOR, 40],
    "d1": [8, 0, 960, 768, DOOR, 40],
    "big": [66, 0, 1100, 880, [-2.3, 2.7, -1.1, 2.9], 200],
}
# The latch at nine angles, under each other: width, height, part of the wall, samples per pixel.
LATCH = [[angle * 3 for angle in range(9)], 0, 728, 224, [-2.95, 7.97, -1.31, 2.05], 128]


def in_container(names: list[str]) -> None:
    from playwright.sync_api import sync_playwright

    software = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]
    with sync_playwright() as p:
        page = p.chromium.launch(args=["--disable-dev-shm-usage", *software]).new_page()
        for name in names:
            scene = "latch" if name == "latch" else "light"
            page.goto(f"file:///site/hallway/{scene}.html")
            if name == "latch":
                run = "v => strip(v[0].map(a => a * Math.PI / 180), ...v.slice(1))"
                url = page.evaluate(run, LATCH)
            else:
                run = "v => render(v[0] * Math.PI / 180, ...v.slice(1))"
                url = page.evaluate(run, PICTURES[name])
            picture = Path(f"/site/src/assets/hall/{name}.webp")
            picture.write_bytes(base64.b64decode(url.split(",")[1]))
            print(name, "is ready", flush=True)


def main() -> None:
    from unlatched.automatic import IMAGE, download_packages

    names = sys.argv[1:] or [*PICTURES, "latch"]
    command = ["docker", "run", "--rm", "--network", "none", "--cpu-shares", "128"]
    command += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "-e", "PYTHONPATH=/p"]
    command += ["-v", f"{download_packages()}:/p:ro", "-v", f"{Path(__file__).parents[1]}:/site"]
    subprocess.run(
        [*command, IMAGE, "python3", "/site/hallway/render.py", "inside", *names], check=True
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["inside"]:
        in_container(sys.argv[2:])
    else:
        main()
