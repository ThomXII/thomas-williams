import sys
from pathlib import Path

# Permite correr los tests sin instalar el paquete (pip install -e . también sirve).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
