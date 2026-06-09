import os
from dotenv import load_dotenv

load_dotenv()

class Settings:
    PROJECT_NAME: str = "G-Nani AI Backend"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"

    # Database
    DB_SERVER: str = os.getenv("DB_SERVER", "localhost")
    DB_NAME: str = os.getenv("DB_NAME") or os.getenv("DB_DATABASE", "YourDatabase")
    DB_USER: str = os.getenv("DB_USER", "")
    DB_PASSWORD: str = os.getenv("DB_PASSWORD", "")
    DB_PORT: int = int(os.getenv("DB_PORT", "1433"))

    # Server
    PORT: int = int(os.getenv("PORT", 8000))

    # Gemini AI
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    # Currency Exchange API
    EXCHANGE_API_URL: str = os.getenv(
        "EXCHANGE_API_URL",
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1",
    )

settings = Settings()
