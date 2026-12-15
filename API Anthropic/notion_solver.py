"""Resolve automaticamente os exercícios de inglês pendentes no Notion.

Versão "autônoma" do notebook 003_Tools_Function.ipynb: a mesma lógica, num script
que pode rodar sozinho (GitHub Actions, cron, Agendador de Tarefas do Windows...).

Cada execução:
1. Procura exercícios com Status = "To solve".
2. Se não houver nenhum, termina na hora, sem chamar o Claude (não gasta tokens).
3. Se houver, roda o loop de tools: o Claude escreve a resolução e o exercício vira "Solved".

Configuração por variáveis de ambiente (ou num arquivo .env):
    ANTHROPIC_API_KEY      obrigatório
    NOTION_TOKEN           obrigatório
    NOTION_DATABASE_ID     obrigatório
    EXPLANATION_LANGUAGE   opcional, padrão "Brazilian Portuguese" (ou "English")
    DRY_RUN                opcional, "true" só mostra a resolução sem escrever no Notion

Rodar à mão:
    python notion_solver.py
"""

import json
import os
import sys

import anthropic
from dotenv import load_dotenv
from notion_client import Client as NotionClient

load_dotenv()  # no GitHub Actions as chaves vêm dos Secrets; localmente, do .env

MODEL = "claude-sonnet-5-5"
MAX_TURNS = 10

# Nomes EXATOS das colunas da base "English Exercises" no Notion
PROP_NAME = "Exercise name"
PROP_PROMPT = "Exercise prompt"
PROP_STATUS = "Status"
PROP_TOPIC = "Topic"
PROP_SOLUTION = "Teacher-friendly solution"
STATUS_TODO = "To solve"
STATUS_DONE = "Solved"

STUDENT_AGE = 8
EXPLANATION_LANGUAGE = os.environ.get("EXPLANATION_LANGUAGE") or "Brazilian Portuguese"
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes")

# Títulos que aparecem na página do Notion, um conjunto por idioma
LABELS_BY_LANGUAGE = {
    "English": {
        "title": "Guided Resolution",
        "example": "Example",
        "steps": "Step by step",
        "answer": "👀 Click here to see the answer",
        "teacher": "Summary for the teacher",
    },
    "Brazilian Portuguese": {
        "title": "Resolução guiada",
        "example": "Exemplo",
        "steps": "Passo a passo",
        "answer": "👀 Clique aqui para ver a resposta",
        "teacher": "Resumo para o professor",
    },
}


def get_labels(language):
    """Títulos no idioma escolhido (inglês se o idioma não estiver na tabela)."""
    return LABELS_BY_LANGUAGE.get(language, LABELS_BY_LANGUAGE["English"])


claude = anthropic.Anthropic()  # usa ANTHROPIC_API_KEY
notion = NotionClient(auth=os.environ["NOTION_TOKEN"])
DATABASE_ID = os.environ["NOTION_DATABASE_ID"]


# ---------------------------------------------------------------------------
# Ler os exercícios do Notion
# ---------------------------------------------------------------------------

def plain_text(rich_text):
    """Junta os pedaços de texto do Notion num texto só."""
    return "".join(part.get("plain_text", "") for part in rich_text)


def get_data_source_id(database_id):
    database = notion.databases.retrieve(database_id=database_id)
    return database["data_sources"][0]["id"]


def read_page_body(page_id):
    """Lê o texto escrito dentro da página (usado se a coluna Exercise prompt estiver vazia)."""
    lines, cursor = [], None
    while True:
        kwargs = {"block_id": page_id}
        if cursor:
            kwargs["start_cursor"] = cursor
        response = notion.blocks.children.list(**kwargs)
        for block in response["results"]:
            content = block.get(block["type"], {})
            text = plain_text(content.get("rich_text", []))
            if text:
                lines.append(text)
        if not response.get("has_more"):
            return "\n".join(lines)
        cursor = response["next_cursor"]


def list_pending_exercises(data_source_id):
    """Devolve os exercícios com Status = To solve."""
    exercises, cursor = [], None
    while True:
        kwargs = {
            "data_source_id": data_source_id,
            "filter": {"property": PROP_STATUS, "select": {"equals": STATUS_TODO}},
        }
        if cursor:
            kwargs["start_cursor"] = cursor
        response = notion.data_sources.query(**kwargs)

        for page in response["results"]:
            props = page["properties"]
            prompt = plain_text(props[PROP_PROMPT]["rich_text"]) or read_page_body(page["id"])
            name = plain_text(props[PROP_NAME]["title"]) or "(sem nome)"
            if not prompt.strip():
                print(f"⚠️  Pulando '{name}': não tem enunciado.")
                continue
            topic = (props[PROP_TOPIC]["select"] or {}).get("name", "")
            exercises.append({"page_id": page["id"], "name": name, "topic": topic, "prompt": prompt})

        if not response.get("has_more"):
            return exercises
        cursor = response["next_cursor"]


# ---------------------------------------------------------------------------
# Escrever a resolução no Notion
# ---------------------------------------------------------------------------

def rich(text):
    """Texto no formato do Notion (no máximo 2000 caracteres por pedaço)."""
    text = text or ""
    return [{"type": "text", "text": {"content": text[i:i + 2000]}} for i in range(0, len(text), 2000)] or [
        {"type": "text", "text": {"content": ""}}
    ]


def block(kind, text, **extra):
    return {"object": "block", "type": kind, kind: {"rich_text": rich(text), **extra}}


def divider():
    return {"object": "block", "type": "divider", "divider": {}}


def write_solution_to_notion(page_id, solution, labels):
    blocks = [
        divider(),
        block("heading_2", labels["title"]),
        block("callout", solution["rule"], icon={"type": "emoji", "emoji": "📘"}),
        block("heading_3", labels["example"]),
        block("quote", solution["example"]),
        block("heading_3", labels["steps"]),
        *[block("numbered_list_item", step) for step in solution["steps"]],
        block("callout", solution["hint"], icon={"type": "emoji", "emoji": "💡"}),
        block("toggle", labels["answer"], children=[block("paragraph", solution["answer"])]),
    ]
    notion.blocks.children.append(block_id=page_id, children=blocks)
    notion.pages.update(
        page_id=page_id,
        properties={
            PROP_STATUS: {"select": {"name": STATUS_DONE}},
            PROP_SOLUTION: {"rich_text": rich(solution["teacher_summary"][:2000])},
        },
    )


def print_solution(solution, labels):
    """Mostra a resolução no log (usado no modo DRY_RUN)."""
    print(f"📘 {solution['rule']}\n")
    print(f"{labels['example']}: {solution['example']}\n")
    for number, step in enumerate(solution["steps"], start=1):
        print(f"  {number}. {step}")
    print(f"\n💡 {solution['hint']}\n")
    print(f"{labels['answer']}:\n{solution['answer']}\n")
    print(f"{labels['teacher']}: {solution['teacher_summary']}")


# ---------------------------------------------------------------------------
# As tools
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "list_pending_exercises",
        "description": (
            "Returns the English exercises in the Notion database that still need a solution "
            "(Status = 'To solve'), as a JSON list with page_id, name, topic and prompt. Call this first."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "save_solution",
        "description": (
            "Saves the guided solution of ONE exercise into its Notion page and marks it as Solved. "
            "Call it once per exercise, with the page_id returned by list_pending_exercises."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "page_id": {
                    "type": "string",
                    "description": "The exercise's page_id, exactly as returned by list_pending_exercises.",
                },
                "rule": {
                    "type": "string",
                    "description": "The idea the child needs (grammar or vocabulary), in 1 to 3 very simple sentences.",
                },
                "example": {
                    "type": "string",
                    "description": "One short example from a child's everyday life, different from the exercise items.",
                },
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "3 to 6 small steps that guide the child to solve it alone, without giving the answers.",
                },
                "hint": {"type": "string", "description": "One extra hint for a child who is stuck."},
                "answer": {
                    "type": "string",
                    "description": "The correct answers, item by item, each with a short 'why'.",
                },
                "teacher_summary": {
                    "type": "string",
                    "description": "2 to 4 sentences for the parent or teacher: the answers and what to reinforce.",
                },
            },
            "required": ["page_id", "rule", "example", "steps", "hint", "answer", "teacher_summary"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


def normalize_id(page_id):
    return page_id.replace("-", "").lower()


class ToolRunner:
    """Executa as tools que o Claude pede e lembra o que já foi salvo nesta execução."""

    def __init__(self, data_source_id, language):
        self.data_source_id = data_source_id
        self.labels = get_labels(language)
        self.known_page_ids = set()  # page_ids que o Python entregou ao Claude
        self.saved_page_ids = set()  # page_ids já salvos nesta execução

    def run(self, name, tool_input):
        if name == "list_pending_exercises":
            exercises = list_pending_exercises(self.data_source_id)
            self.known_page_ids.update(normalize_id(e["page_id"]) for e in exercises)
            return json.dumps(exercises, ensure_ascii=False)

        if name == "save_solution":
            page_id = normalize_id(tool_input["page_id"])
            if page_id not in self.known_page_ids:
                raise ValueError("Unknown page_id. Use a page_id returned by list_pending_exercises.")
            if page_id in self.saved_page_ids:
                raise ValueError("This exercise was already saved. Do not save it again.")
            if DRY_RUN:
                print_solution(tool_input, self.labels)
            else:
                write_solution_to_notion(page_id, tool_input, self.labels)
            self.saved_page_ids.add(page_id)
            return "Saved." if not DRY_RUN else "Saved (dry run: nothing was written to Notion)."

        raise ValueError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# O system prompt e o loop de tools
# ---------------------------------------------------------------------------

def build_system_prompt(language):
    return f"""You prepare written, guided solutions for English-as-a-second-language exercises.
The readers are {STUDENT_AGE}-year-old children, reading together with a parent or teacher.

Workflow:
1. Call list_pending_exercises to get the exercises.
2. For each exercise, call save_solution once with its page_id. You may save several exercises at once.
3. When all are saved, reply with one short line per exercise saying it is done.
   If an exercise is unclear or incomplete, don't guess: skip it and say why.

Language:
- Write rule, steps, hint, teacher_summary and your final reply in {language}.
  Do this even if the exercises, the Notion pages or this conversation use another language.
- Keep English words, sentences and answers in English.

How to write each solution:
- A {STUDENT_AGE}-year-old must understand it: short sentences, common words, no grammar jargon.
  If you need a word like "verb", explain it with an example.
- The steps lead the child to find the answer alone. Reveal the answers only in the answer field:
  it stays hidden in a toggle until the child opens it.
- The example must be different from the exercise items, so it doesn't give an answer away.
- Be warm and encouraging. An emoji now and then is fine."""


def solve_pending_exercises(data_source_id, language):
    """Roda o loop de tools. Devolve True se terminou bem, False se algo deu errado."""
    runner = ToolRunner(data_source_id, language)
    messages = [{"role": "user", "content": "Please solve the pending English exercises in Notion."}]

    for _ in range(MAX_TURNS):
        response = claude.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=build_system_prompt(language),
            tools=TOOLS,
            messages=messages,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "refusal":
            print("❌ O modelo recusou o pedido.")
            return False
        if response.stop_reason == "max_tokens":
            print("❌ A resposta ficou longa demais (max_tokens).")
            return False
        if response.stop_reason == "pause_turn":
            continue
        if response.stop_reason != "tool_use":
            print("\n✅ " + "".join(b.text for b in response.content if b.type == "text"))
            return True

        tool_results = []
        for item in response.content:
            if item.type != "tool_use":
                continue
            print(f"🔧 {item.name}")
            try:
                result = runner.run(item.name, item.input)
                tool_results.append({"type": "tool_result", "tool_use_id": item.id, "content": result})
            except Exception as error:
                print(f"   ⚠️ {error}")
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": item.id, "content": f"Error: {error}", "is_error": True}
                )
        messages.append({"role": "user", "content": tool_results})

    print(f"⚠️ Parei depois de {MAX_TURNS} rodadas.")
    return False


def main():
    data_source_id = get_data_source_id(DATABASE_ID)

    pending = list_pending_exercises(data_source_id)
    if not pending:
        print("Nenhum exercício com Status = 'To solve'. Nada a fazer.")
        return 0

    print(f"🌐 Idioma: {EXPLANATION_LANGUAGE} | DRY_RUN: {DRY_RUN}")
    print(f"📝 {len(pending)} exercício(s) pendente(s):")
    for exercise in pending:
        print(f"- {exercise['name']} [{exercise['topic']}]")

    return 0 if solve_pending_exercises(data_source_id, EXPLANATION_LANGUAGE) else 1


if __name__ == "__main__":
    sys.exit(main())
