"""The only place that talks to the model. Agents depend on the LLM protocol,
so tests can swap in a fake and run with no Azure at all."""

import json
from dataclasses import dataclass
from typing import Protocol


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0

    def as_json(self) -> dict:
        return json.loads(self.text)


class LLM(Protocol):
    def complete(
        self,
        instructions: str,
        prompt: str,
        json_schema: dict | None = None,
        max_output_tokens: int = 600,
    ) -> LLMResult: ...


class AzureOpenAILLM:
    """Azure AI Foundry deployment through the OpenAI v1 Responses API.
    Authentication is the managed identity (no API key anywhere)."""

    def __init__(self, client, deployment: str):
        self.client = client
        self.deployment = deployment

    def complete(self, instructions, prompt, json_schema=None, max_output_tokens=600):
        kwargs = {}
        if json_schema:
            # Structured output: the model must return JSON that matches the schema.
            kwargs["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": json_schema["name"],
                    "schema": json_schema["schema"],
                    "strict": True,
                }
            }
        response = self.client.responses.create(
            model=self.deployment,
            instructions=instructions,
            input=prompt,
            max_output_tokens=max_output_tokens,
            temperature=0,
            **kwargs,
        )
        usage = getattr(response, "usage", None)
        return LLMResult(
            text=response.output_text,
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
        )
