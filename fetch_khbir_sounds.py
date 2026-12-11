"""
fetch_khbir_sounds.py
Downloads the real recordings the Khbir series uses (dogs, cats, roosters, morning birds, an old pendulum clock) into assets/sfx/kh_*.
The old fridge, the cat fight, the dogs in the far derbs and the dawn are then built from them in medina_sfx.py.

    python fetch_khbir_sounds.py

Licences: the Mixkit ones are under the Mixkit Sound Effects License (free in videos, commercial use allowed, no credit needed, but the files may not be
redistributed) - so they are NOT committed (assets/sfx/kh_* is git-ignored); this script is how another machine gets them. The five cat recordings from
OpenGameArt are CC0 (Kerzoven's "Cat Purr & Meow" and IgnasD's "Meow").
"""
import re
import urllib.request
from pathlib import Path

OUT = Path(__file__).parent / "assets" / "sfx"
UA = {"User-Agent": "Mozilla/5.0"}
MIXKIT = {"dog": {"60": "dog_horde", "54": "dog_bark_angry", "51": "dog_bark_big", "1": "dog_bark_twice", "59": "dog_growl_giant", "53": "dog_growl_agitated",
                  "56": "dog_growl_medium", "50": "dog_snarl", "58": "dog_pant_walk", "466": "dog_whimper", "49": "dog_sniff"},
          "cat": {"87": "cat_pain_meow", "45": "cat_hungry_meow", "86": "cat_attention_meow", "94": "cat_angry_meow", "89": "cat_angry_roar", "88": "cat_scary_roar", "90": "cat_moan"},
          "rooster": {"2462": "rooster_morning", "2470": "rooster_short", "1756": "hens_rooster_ambience"},
          "bird": {"2472": "birds_morning_long", "2467": "birds_morning_2", "2464": "morning_garden", "7": "farm_morning"},
          "clock": {"1072": "clock_pendulum", "1070": "clock_big_old", "1060": "clock_wall"}}
OGA = {"cat_mewfood.wav": "kh_oga_cat_mewfood.wav", "cat_mewpurr.wav": "kh_oga_cat_mewpurr.wav", "cat_mewpurr2.wav": "kh_oga_cat_mewpurr2.wav",
       "cat_softmew.wav": "kh_oga_cat_softmew.wav", "Meow.ogg": "kh_oga_meow.ogg"}


def get(url: str) -> bytes:
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60).read()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    n = 0
    for cat, want in MIXKIT.items():
        page = get(f"https://mixkit.co/free-sound-effects/{cat}/").decode("utf-8", "ignore")
        for url in re.findall(r'data-audio-player-preview-url-value="([^"]+\.mp3)"', page):
            sid = url.split("/")[-1].split("-")[0]
            if sid in want and not list(OUT.glob(f"kh_{want[sid]}.*")):
                (OUT / f"kh_{want[sid]}.mp3").write_bytes(get(url)); n += 1
    for remote, local in OGA.items():
        if not (OUT / local).exists():
            (OUT / local).write_bytes(get(f"https://opengameart.org/sites/default/files/{remote}")); n += 1
    print(f"downloaded {n} new file(s); {len(list(OUT.glob('kh_*')))} in {OUT}")


if __name__ == "__main__":
    main()
