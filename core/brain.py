import threading
from google import genai
from config import settings
from core.human_chat import BrainReply, parse_human_reply
from core.memory import Memory

MAX_TOOL_ROUNDS = 4


class Brain:
    """Thread-safe Gemini Interactions API wrapper with tool calling and memory."""

    def __init__(self, model_name=None, fallback_model=None, memory=None):
        self.model_name = model_name or settings.DEFAULT_LLM_MODEL
        self.fallback_model = fallback_model or settings.FALLBACK_LLM_MODEL
        print(
            f"Initializing LLM (Primary: {self.model_name}, Fallback: {self.fallback_model})..."
        )

        self.client = genai.Client(api_key=settings.get_api_key())
        self.persona = settings.load_persona()
        self.memory = memory or Memory()

        # Maintain one lock per room so concurrent rooms do not block each other.
        self._room_locks = {}
        self._locks_guard = threading.Lock()

    def _get_room_lock(self, room_id):
        with self._locks_guard:
            lock = self._room_locks.get(room_id)
            if lock is None:
                lock = threading.Lock()
                self._room_locks[room_id] = lock
            return lock

    def _build_system_instruction(
        self,
        current_name,
        user_platform,
        user_id,
        mode="chat",
        name_changed=False,
        stored_fact=None,
    ):
        if mode == "voice":
            raw_voice = (
                self.persona.get("voice_prompt")
                or self.persona.get("context")
                or "You are Elysia, a warm, natural conversational AI voice assistant."
            )
            voice_context = raw_voice.replace("YOURNAME", current_name)
            voice_directives = [
                f"Current platform: {user_platform} (spoken voice channel).",
                f"Active speaker name: {current_name}.",
                "Reply in 1 to 3 concise, natural spoken sentences with NO markdown, NO emojis, NO bullet lists, and NO '|||' separators.",
                "Never repeat the '[Speaker: Name]' tag or prefix your reply with any name.",
                "Call Discord tools immediately when requested. If show_alternative_songs is called, casually tell the user in Indonesian to check the voice channel chat list and mention the track number.",
            ]
            if name_changed:
                voice_directives.append(
                    f"The user just told you their preferred name is '{current_name}'. Acknowledge it naturally."
                )
            if stored_fact:
                voice_directives.append(
                    f"You just saved this fact to long-term memory for {current_name}: '{stored_fact}'. Acknowledge it briefly if natural."
                )
            memory_context = self.memory.build_memory_context(user_id)
            parts = [voice_context, "\n".join(voice_directives)]
            if memory_context:
                parts.append(memory_context)
            return "\n\n".join(parts)

        raw_context = (
            self.persona.get("chat_prompt")
            or self.persona.get("context")
            or "You are Elysia, a warm and helpful personal AI assistant."
        )
        persona_context = raw_context.replace("YOURNAME", current_name)

        directives = [
            f"Current platform: {user_platform}.",
            f"Active speaker name: {current_name}.",
            "User messages include a '[Speaker: Name]' tag for context only. Never repeat that tag or prefix your reply with any name.",
        ]

        if mode == "assistant":
            directives.append(
                "The user triggered assistant mode (e.g. 'Ok Elysia'). Be crisp, direct, and action-oriented. Call tools immediately when requested."
            )
        if name_changed:
            directives.append(
                f"The user just told you their preferred name is '{current_name}'. Acknowledge it naturally."
            )
        if stored_fact:
            directives.append(
                f"You just saved this fact to long-term memory for {current_name}: '{stored_fact}'. Acknowledge it briefly if natural."
            )

        memory_context = self.memory.build_memory_context(user_id)
        parts = [persona_context, "\n".join(directives)]
        if memory_context:
            parts.append(memory_context)
        return "\n\n".join(parts)

    def build_voice_system_instruction(self, user_id="local_user", default_name=None):
        """Build the spoken live-voice system instruction sharing Elysia's memory."""
        resolved_name = self.memory.get_user_name(
            user_id, default_name or settings.DEFAULT_USER_NAME
        )
        raw_voice = (
            self.persona.get("voice_prompt")
            or self.persona.get("context")
            or "You are Elysia, a warm, natural conversational AI voice assistant."
        )
        voice_context = raw_voice.replace("YOURNAME", resolved_name)
        memory_context = self.memory.build_memory_context(user_id)
        parts = [voice_context, f"Current speaker name: {resolved_name}."]
        if memory_context:
            parts.append(memory_context)
        return "\n\n".join(parts)

    def _build_input_steps(self, history, speaker_name, user_text):
        steps = []
        for entry in history:
            role = entry.get("role")
            text = (entry.get("text") or "").strip()
            if not text:
                continue
            if role == "user":
                speaker = entry.get("speaker", "User")
                steps.append(
                    {
                        "type": "user_input",
                        "content": [
                            {"type": "text", "text": f"[Speaker: {speaker}] {text}"}
                        ],
                    }
                )
            elif role == "model":
                steps.append(
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": text}],
                    }
                )

        steps.append(
            {
                "type": "user_input",
                "content": [
                    {"type": "text", "text": f"[Speaker: {speaker_name}] {user_text}"}
                ],
            }
        )
        return steps

    def _extract_response_text(self, interaction):
        output_text = getattr(interaction, "output_text", None)
        if output_text and output_text.strip():
            return output_text.strip()

        steps = getattr(interaction, "steps", None) or []
        for step in reversed(steps):
            if getattr(step, "type", None) != "model_output":
                continue
            content = getattr(step, "content", None) or []
            texts = [
                getattr(item, "text", "")
                for item in content
                if getattr(item, "type", None) == "text" and getattr(item, "text", "")
            ]
            if texts:
                return "".join(texts).strip()
        return ""

    def _extract_function_calls(self, interaction):
        calls = []
        for step in getattr(interaction, "steps", None) or []:
            if getattr(step, "type", None) == "function_call":
                calls.append(step)
        return calls

    def _create_interaction(self, model, input_steps, system_instruction, tools=None):
        effective_tools = list(tools) if tools else None
        if effective_tools and str(model).lower().startswith("gemma-"):
            # Gemma 4 models do not support Google Search grounding on Gemini API.
            effective_tools = [
                t for t in effective_tools if t.get("type") != "google_search"
            ] or None

        kwargs = {
            "model": model,
            "input": input_steps,
            "system_instruction": system_instruction,
            "generation_config": {"thinking_level": "minimal"},
            "store": False,
        }
        if effective_tools:
            kwargs["tools"] = effective_tools

        try:
            return self.client.interactions.create(**kwargs)
        except Exception as exc:
            err_lower = str(exc).lower()
            # Retry without thinking_level if rejected by the target model.
            if "thinking_level" in err_lower or "generation_config" in err_lower:
                kwargs.pop("generation_config", None)
                try:
                    return self.client.interactions.create(**kwargs)
                except Exception as retry_exc:
                    exc = retry_exc
                    err_lower = str(retry_exc).lower()

            # Retry with custom function tools only if combining google_search fails.
            if effective_tools and any(t.get("type") == "google_search" for t in effective_tools):
                if "google_search" in err_lower or "tool" in err_lower:
                    custom_only = [t for t in effective_tools if t.get("type") != "google_search"]
                    if custom_only:
                        kwargs["tools"] = custom_only
                    else:
                        kwargs.pop("tools", None)
                    try:
                        return self.client.interactions.create(**kwargs)
                    except Exception as tool_retry_exc:
                        exc = tool_retry_exc
                        err_lower = str(tool_retry_exc).lower()

            # Never swallow quota, billing, auth, or rate-limit errors.
            is_quota_or_auth = any(
                k in err_lower
                for k in ("quota", "rate", "429", "401", "403", "billing", "permission", "resource_exhausted")
            )
            if (
                not is_quota_or_auth
                and kwargs.get("tools")
                and ("tool" in err_lower or "function" in err_lower)
                and ("not supported" in err_lower or "unsupported" in err_lower or "invalid" in err_lower)
            ):
                kwargs.pop("tools", None)
                return self.client.interactions.create(**kwargs)
            raise exc

    def _run_model_loop(
        self, model, input_steps, system_instruction, tools=None, tool_executor=None
    ):
        working_steps = list(input_steps)
        tool_events = []

        for _ in range(MAX_TOOL_ROUNDS):
            interaction = self._create_interaction(
                model, working_steps, system_instruction, tools=tools
            )
            calls = self._extract_function_calls(interaction)

            if calls and tool_executor is not None:
                for call in calls:
                    call_id = getattr(call, "id", "")
                    call_name = getattr(call, "name", "")
                    call_args = getattr(call, "arguments", None) or {}
                    if not isinstance(call_args, dict):
                        call_args = {}

                    working_steps.append(
                        {
                            "type": "function_call",
                            "id": call_id,
                            "name": call_name,
                            "arguments": call_args,
                        }
                    )
                    try:
                        result_str = str(tool_executor(call_name, call_args))
                        is_error = False
                    except Exception as tool_exc:
                        result_str = f"Error running {call_name}: {tool_exc}"
                        is_error = True

                    tool_events.append(f"{call_name}: {result_str}")
                    working_steps.append(
                        {
                            "type": "function_result",
                            "call_id": call_id,
                            "name": call_name,
                            "result": result_str,
                            "is_error": is_error,
                        }
                    )
                continue

            text = self._extract_response_text(interaction)
            if not text:
                raise RuntimeError(f"Model '{model}' returned an empty response.")
            return text, tool_events

        raise RuntimeError(f"Model '{model}' exceeded max tool call rounds.")

    def think_rich(
        self,
        user_text,
        user_id="unknown",
        user_platform="discord",
        default_name=None,
        room_id=None,
        mode="chat",
        tools=None,
        tool_executor=None,
        model_override=None,
        fallback_override=None,
    ):
        """Process a user turn and return a structured BrainReply with optional tool calls."""
        resolved_room = str(room_id or user_platform)
        resolved_default_name = default_name or settings.DEFAULT_USER_NAME
        primary_model = model_override or self.model_name
        secondary_model = (
            fallback_override if fallback_override is not None else self.fallback_model
        )
        lock = self._get_room_lock(resolved_room)

        with lock:
            stored_name = self.memory.get_user_name(user_id)
            new_name = self.memory.check_and_update_name(user_id, user_text)
            if new_name:
                current_name = new_name
                name_changed = True
            else:
                current_name = stored_name if stored_name else resolved_default_name
                name_changed = False

            stored_fact = self.memory.extract_and_store_fact(user_id, user_text)
            history = self.memory.get_room_history(resolved_room)
            system_instruction = self._build_system_instruction(
                current_name=current_name,
                user_platform=user_platform,
                user_id=user_id,
                mode=mode,
                name_changed=name_changed,
                stored_fact=stored_fact,
            )
            input_steps = self._build_input_steps(history, current_name, user_text)

            raw_text = None
            tool_events = []
            try:
                raw_text, tool_events = self._run_model_loop(
                    primary_model,
                    input_steps,
                    system_instruction,
                    tools=tools,
                    tool_executor=tool_executor,
                )
            except Exception as primary_err:
                print(
                    f"Warning: primary model '{primary_model}' failed: {primary_err}"
                )
                if secondary_model and secondary_model != primary_model:
                    try:
                        raw_text, tool_events = self._run_model_loop(
                            secondary_model,
                            input_steps,
                            system_instruction,
                            tools=tools,
                            tool_executor=tool_executor,
                        )
                    except Exception as fallback_err:
                        print(
                            f"Error: fallback model '{secondary_model}' failed: {fallback_err}"
                        )

            if raw_text is None:
                fallback_msg = "Sorry, I'm having trouble responding right now. Try again in a moment?"
                return BrainReply(bubbles=[fallback_msg], spoken_text=fallback_msg)

            reply = parse_human_reply(
                raw_text,
                speaker_names=(
                    current_name,
                    settings.ASSISTANT_NAME,
                    "Elysia",
                    "Syna",
                    "Assistant",
                ),
            )
            reply.tool_events = tool_events
            if reply.spoken_text:
                self.memory.append_turn(
                    resolved_room, current_name, user_text, reply.spoken_text
                )
            return reply

    def think(
        self,
        user_text,
        user_id="unknown",
        user_platform="terminal",
        default_name=None,
        room_id=None,
    ):
        """Simple string wrapper for Terminal mode and legacy callers."""
        return self.think_rich(
            user_text=user_text,
            user_id=user_id,
            user_platform=user_platform,
            default_name=default_name,
            room_id=room_id,
            mode="chat",
        ).spoken_text

    def reset_room(self, room_id):
        """Clear conversation history for the given room."""
        resolved_room = str(room_id)
        with self._get_room_lock(resolved_room):
            self.memory.clear_room_history(resolved_room)

    def remember_fact(self, user_id, fact, is_global=False):
        """Explicitly store a long-term fact for a user or globally."""
        if is_global:
            return self.memory.add_global_fact(fact)
        return self.memory.add_user_fact(user_id, fact)
