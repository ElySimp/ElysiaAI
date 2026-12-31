import datetime
import json
import os
import re
import threading
from config import settings

USERS_MEMORY_FILE = os.path.join("data", "memories", "users.json")
LONG_TERM_MEMORY_FILE = os.path.join("data", "memories", "long_term_memory.json")

_INVALID_NAMES = {
    "here",
    "back",
    "fine",
    "good",
    "ok",
    "okay",
    "sorry",
    "tired",
    "hungry",
    "done",
    "ready",
    "sure",
}

_NAME_PATTERNS = [
    r"(?:call me|panggil (?:aku|saya|gue|gw))\s+([a-zA-Z0-9_\- ]+)",
    r"(?:my name is|nama (?:aku|saya|gue|gw)\s+(?:adalah|itu)?\s*)([a-zA-Z0-9_\- ]+)",
]

_NAME_TRAILING_SPLIT = re.compile(
    r"\b(?:from now on|please|pls|ok|okay|thanks|thank you|and|because|but|ya|yah|dong|aja|mulai sekarang|oke)\b",
    re.IGNORECASE,
)

_FACT_PATTERNS = [
    r"(?:remember that|remember|ingat(?:kan)? bahwa|ingat|jangan lupa)\s+(.+)",
]

MAX_GLOBAL_FACTS = 50
MAX_USER_FACTS = 30


class Memory:
    """Thread-safe persistent store for user profiles, facts, and room history."""

    def __init__(self, users_file=None, long_term_file=None):
        self.users_file = users_file or USERS_MEMORY_FILE
        self.long_term_file = long_term_file or LONG_TERM_MEMORY_FILE
        self._lock = threading.RLock()

        self._ensure_file(self.users_file, {})
        self._ensure_file(
            self.long_term_file,
            {"global_facts": [], "user_facts": {}, "conversations": {}},
        )
        self.users = self._load_json(self.users_file, {})
        self.long_term = self._load_long_term_memory()

    def _ensure_file(self, path, default_payload):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if not os.path.exists(path):
            self._write_json_atomic(path, default_payload)

    def _load_json(self, path, fallback):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, type(fallback)) else fallback
        except (OSError, json.JSONDecodeError):
            return fallback

    def _load_long_term_memory(self):
        raw = self._load_json(self.long_term_file, {})
        if not isinstance(raw, dict):
            raw = {}

        global_facts = raw.get("global_facts", [])
        if not isinstance(global_facts, list):
            global_facts = []

        user_facts = raw.get("user_facts", {})
        if not isinstance(user_facts, dict):
            user_facts = {}

        # Migrate legacy list-based conversations field to a per-room dict.
        conversations = raw.get("conversations", {})
        if isinstance(conversations, list) or not isinstance(conversations, dict):
            conversations = {}

        return {
            "global_facts": global_facts,
            "user_facts": user_facts,
            "conversations": conversations,
        }

    def _write_json_atomic(self, path, payload):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=4, ensure_ascii=False)
        os.replace(tmp_path, path)

    def _save_users(self):
        self._write_json_atomic(self.users_file, self.users)

    def _save_long_term(self):
        self._write_json_atomic(self.long_term_file, self.long_term)

    # --- User names ---

    def get_user_name(self, user_id, default_name=None):
        with self._lock:
            return self.users.get(str(user_id), {}).get("name", default_name)

    def set_user_name(self, user_id, name):
        user_id = str(user_id)
        with self._lock:
            if user_id not in self.users:
                self.users[user_id] = {}
            self.users[user_id]["name"] = name
            self._save_users()
        print(f"Memory updated: user {user_id} is now '{name}'")

    def check_and_update_name(self, user_id, text):
        """Extract a requested preferred name from text and persist it if valid."""
        if not text:
            return None

        for pattern in _NAME_PATTERNS:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue

            raw_candidate = match.group(1)
            trimmed = _NAME_TRAILING_SPLIT.split(raw_candidate, maxsplit=1)[0]
            new_name = re.sub(r"\s+", " ", trimmed).strip(" .!?,;:\"'")

            words = new_name.split()
            if (
                2 <= len(new_name) <= 24
                and 1 <= len(words) <= 3
                and new_name.lower() not in _INVALID_NAMES
            ):
                self.set_user_name(user_id, new_name)
                return new_name
        return None

    # --- Long-term facts ---

    def add_user_fact(self, user_id, fact):
        """Persist a deduplicated fact associated with a specific user."""
        cleaned = re.sub(r"\s+", " ", (fact or "").strip()).strip(" .!")
        if len(cleaned) < 3:
            return None

        key = str(user_id)
        with self._lock:
            facts = self.long_term["user_facts"].setdefault(key, [])
            if any(existing.lower() == cleaned.lower() for existing in facts):
                return cleaned
            facts.append(cleaned)
            if len(facts) > MAX_USER_FACTS:
                self.long_term["user_facts"][key] = facts[-MAX_USER_FACTS:]
            self._save_long_term()
        return cleaned

    def add_global_fact(self, fact):
        """Persist a deduplicated global fact shared across all conversations."""
        cleaned = re.sub(r"\s+", " ", (fact or "").strip()).strip(" .!")
        if len(cleaned) < 3:
            return None

        with self._lock:
            facts = self.long_term["global_facts"]
            if any(existing.lower() == cleaned.lower() for existing in facts):
                return cleaned
            facts.append(cleaned)
            if len(facts) > MAX_GLOBAL_FACTS:
                self.long_term["global_facts"] = facts[-MAX_GLOBAL_FACTS:]
            self._save_long_term()
        return cleaned

    def get_user_facts(self, user_id):
        with self._lock:
            return list(self.long_term["user_facts"].get(str(user_id), []))

    def get_global_facts(self):
        with self._lock:
            return list(self.long_term["global_facts"])

    def extract_and_store_fact(self, user_id, text):
        """Detect explicit 'remember ...' statements and store them as user facts."""
        if not text:
            return None

        for pattern in _FACT_PATTERNS:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            fact = re.sub(r"\s+", " ", match.group(1)).strip(" .!?,;:\"'")
            if 5 <= len(fact) <= 200:
                return self.add_user_fact(user_id, fact)
        return None

    def build_memory_context(self, user_id):
        """Return a concise plain-text memory block for the active speaker."""
        with self._lock:
            global_facts = list(self.long_term["global_facts"][-10:])
            user_facts = list(self.long_term["user_facts"].get(str(user_id), [])[-10:])

        lines = []
        if global_facts:
            lines.append("Shared facts to keep in mind:")
            lines.extend(f"- {fact}" for fact in global_facts)
        if user_facts:
            lines.append("Known facts about the current speaker:")
            lines.extend(f"- {fact}" for fact in user_facts)
        return "\n".join(lines)

    # --- Room-scoped bounded conversation history ---

    def get_room_history(self, room_id, max_turns=None):
        """Return up to max_turns * 2 recent messages for the given room."""
        limit = (max_turns if max_turns is not None else settings.MAX_HISTORY_TURNS) * 2
        with self._lock:
            history = self.long_term["conversations"].get(str(room_id), [])
            if limit <= 0:
                return []
            return list(history[-limit:])

    def append_turn(self, room_id, speaker, user_text, assistant_text, max_turns=None):
        """Append one user/model exchange to the room history and trim to bound."""
        limit = (max_turns if max_turns is not None else settings.MAX_HISTORY_TURNS) * 2
        key = str(room_id)
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()

        with self._lock:
            history = self.long_term["conversations"].setdefault(key, [])
            history.append(
                {
                    "role": "user",
                    "speaker": speaker,
                    "text": user_text,
                    "timestamp": timestamp,
                }
            )
            history.append(
                {
                    "role": "model",
                    "speaker": settings.ASSISTANT_NAME,
                    "text": assistant_text,
                    "timestamp": timestamp,
                }
            )
            if limit > 0 and len(history) > limit:
                self.long_term["conversations"][key] = history[-limit:]
            self._save_long_term()

    def clear_room_history(self, room_id):
        """Clear saved conversation history for a single room."""
        key = str(room_id)
        with self._lock:
            if key in self.long_term["conversations"]:
                self.long_term["conversations"][key] = []
                self._save_long_term()
