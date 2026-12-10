"""Why a file was refused. Every ingestion failure is one of these codes with a plain reason: never silent."""

CODES = {
    "EMPTY_FILE": 422, "TOO_LARGE": 413, "BAD_FILENAME": 422, "BAD_PATH": 422, "UNSUPPORTED_FORMAT": 415,
    "CORRUPT": 422, "ENCRYPTED": 422, "TOO_MANY_PAGES": 413, "NO_TEXT": 422, "OCR_TIMEOUT": 422,
    "UNSAFE_ARCHIVE": 422, "TRANSCRIPTION_TIMEOUT": 422,
    "OCR_UNAVAILABLE": 503, "TRANSCRIPTION_UNAVAILABLE": 503,
}


class IngestError(Exception):
    def __init__(self, code: str, message: str):
        assert code in CODES, code
        super().__init__(message)
        self.code = code
