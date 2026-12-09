import os

VERSION = "02.16"
CHANGES = [
    "Названия комнат и ограничения публикации в каталоге.",
]


def build_info():
    commit = os.getenv("BUILD_COMMIT", "unknown")
    return dict(version=VERSION, commit=commit,
                short_commit=commit[:8] if commit != "unknown" else "не указан",
                built_at=os.getenv("BUILD_DATE", "не указана"), changes=CHANGES)
