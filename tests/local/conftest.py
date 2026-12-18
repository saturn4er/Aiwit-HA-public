import sys
from pathlib import Path

# Appended: the integration's select.py must not shadow the stdlib module.
sys.path.append(str(Path(__file__).resolve().parents[2] / "custom_components" / "aiwit"))
