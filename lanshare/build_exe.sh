#!/bin/sh
pip3 install -r requirements.txt && pyinstaller --onefile --windowed --name LANShare app.py
