"""CGPA: Compositor-Grounded Perception Attestation for computer-use agents."""
from .cdp import CDP, FrameSessions, PlaywrightSessions
from .guard import Guard
from .ocr import EasyOCRBackend, NullOCR, RapidOCRBackend, TesseractOCR, TesserocrOCR, default_backend
from .point import PointObservation, ScreenObservation
from .policy import Policy
from .types import Observation, Rect, StageResult, Status, Verdict

__all__ = ["CDP", "EasyOCRBackend", "FrameSessions", "Guard", "NullOCR", "Observation", "PlaywrightSessions", "PointObservation", "ScreenObservation",
           "Policy", "RapidOCRBackend", "Rect", "StageResult", "Status", "TesseractOCR", "TesserocrOCR", "Verdict",
           "default_backend"]
__version__ = "0.6.1"
