import json
import os
from pathlib import Path
from handbrake import HandBrake
from makemkv import MakeMKV
from enum import Enum, auto
from tqdm import tqdm
from threading import Thread

class RipperInterface:
    def __init__(self):
        self.device = '/dev/sr0'

def main() -> None:
    interface = RipperInterface()
    # jack = Ripper()
    # print(jack.disc_check())
    # jack.get_titles()

if __name__ == "__main__":
    main()
