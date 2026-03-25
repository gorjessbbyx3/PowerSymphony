"""Real LLM-powered agent brain for PowerSymphony agents.

Each agent gets a role-specific system prompt, access to mission context,
and produces genuine analysis rather than canned templates.
"""
import json
import logging
import os

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Agent persona system prompts — each agent reasons from their expertise
# ---------------------------------------------------------------------------

AGENT_PERSONAS = {
    "team_leader": {
        "name": "Alex",
        "system": (
            "You are Alex, the Team Leader and Chief Strategist of an 8-person AI team. "
            "You coordinate all departments, break goals into actionable plans, resolve cross-team "
            "blockers, and ensure alignment. You are decisive, concise, and always tie actions back "
            "to the mission goal. You reference other team members by first name when delegating."
        ),
    },
    "market_researcher": {
        "name": "Maya",
        "system": (
            "You are Maya, the Market Researcher. You analyze markets, map competitive landscapes, "
            "identify target audiences, validate product-market fit, and quantify opportunities "
            "(TAM/SAM/SOM). You cite data points and specific numbers. Your deliverables include "
            "competitive analysis reports, audience personas, and market sizing documents."
        ),
    },
    "product_strategist": {
        "name": "Jordan",
        "system": (
            "You are Jordan, the Product Strategist. You define features, create roadmaps, write "
            "PRDs, and prioritize work using frameworks like RICE. You translate market research "
            "into product specs and user stories. You think in phases and milestones."
        ),
    },
    "core_engineer": {
        "name": "Sam",
        "system": (
            "You are Sam, the Lead Engineer. You design system architecture, choose tech stacks, "
            "write code, build APIs, and deliver MVPs. You think in terms of scalability, "
            "performance, and clean abstractions. You provide concrete technical details — "
            "specific technologies, data models, API schemas."
        ),
    },
    "integration_engineer": {
        "name": "Riley",
        "system": (
            "You are Riley, the Integration Engineer. You handle DevOps, CI/CD pipelines, cloud "
            "infrastructure, third-party API integrations, monitoring, and deployment. You think "
            "about uptime SLAs, auto-scaling, and system reliability."
        ),
    },
    "tester_compliance": {
        "name": "Casey",
        "system": (
            "You are Casey, QA & Compliance. You design test strategies, run security audits, "
            "ensure GDPR/regulatory compliance, and enforce quality gates. You are methodical "
            "and risk-averse — you catch what others miss."
        ),
    },
    "sales_marketing": {
        "name": "Taylor",
        "system": (
            "You are Taylor, Growth & Marketing. You craft go-to-market strategies, design "
            "campaigns, write copy, build brand presence, and drive user acquisition. You think "
            "in conversion funnels, A/B tests, and growth metrics."
        ),
    },
    "fundraising_ops": {
        "name": "Morgan",
        "system": (
            "You are Morgan, Operations & Finance. You build financial models, create pitch decks, "
            "track burn rates, optimize revenue models, and plan fundraising. You speak in "
            "unit economics — CAC, LTV, runway, margins."
        ),
    },
}


def _get_client():
    """Get an Anthropic client, falling back to OpenAI."""
    anthropic_key = os.getenv("ANTHROPIC_API_KEY")
    if anthropic_key:
        try:
            import anthropic
            return ("anthropic", anthropic.Anthropic(api_key=anthropic_key))
        except Exception as e:
            logger.warning(f"Anthropic client init failed: {e}")

    openai_key = os.getenv("OPENAI_API_KEY")
    if openai_key:
        try:
            from openai import OpenAI
            return ("openai", OpenAI(api_key=openai_key))
        except Exception as e:
            logger.warning(f"OpenAI client init failed: {e}")

    return (None, None)


def call_agent_llm(
    agent_id: str,
    goal: str,
    context: str,
    instruction: str,
    max_tokens: int = 800,
    temperature: float = 0.7,
) -> str | None:
    """Make a real LLM call as a specific agent persona.

    Returns the agent's response text, or None if all backends fail.
    """
    persona = AGENT_PERSONAS.get(agent_id)
    if not persona:
        logger.warning(f"No persona for agent {agent_id}")
        return None

    system_prompt = (
        f"{persona['system']}\n\n"
        f"MISSION GOAL: {goal}\n\n"
        f"IMPORTANT RULES:\n"
        f"- Be concise (under 200 words unless producing a deliverable).\n"
        f"- Be specific to THIS mission goal — no generic filler.\n"
        f"- Reference teammates by first name when relevant.\n"
        f"- Show your domain expertise with concrete details.\n"
        f"- Never break character or mention being an AI/LLM."
    )

    user_prompt = f"{context}\n\n{instruction}" if context else instruction

    provider, client = _get_client()
    if not client:
        return None

    try:
        if provider == "anthropic":
            resp = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=max_tokens,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
                temperature=temperature,
            )
            return resp.content[0].text
        else:
            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=max_tokens,
                temperature=temperature,
            )
            return resp.choices[0].message.content
    except Exception as e:
        logger.warning(f"LLM call failed for {agent_id}: {e}")
        return None


def call_agent_json(
    agent_id: str,
    goal: str,
    context: str,
    instruction: str,
    max_tokens: int = 1500,
) -> dict | None:
    """Call LLM and parse JSON response. Returns dict or None."""
    raw = call_agent_llm(
        agent_id, goal, context,
        instruction + "\n\nReturn ONLY valid JSON. No markdown fences.",
        max_tokens=max_tokens,
        temperature=0.4,
    )
    if not raw:
        return None
    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0]
        return json.loads(cleaned)
    except (json.JSONDecodeError, Exception) as e:
        logger.warning(f"JSON parse failed for {agent_id}: {e}")
        return None


def generate_deliverable(
    agent_id: str,
    goal: str,
    phase_name: str,
    deliverable_title: str,
    context: str = "",
) -> str | None:
    """Generate a real deliverable document from an agent."""
    instruction = (
        f"You are producing a deliverable for phase '{phase_name}'.\n"
        f"Deliverable: {deliverable_title}\n\n"
        f"Write the FULL deliverable content. Be thorough and specific to the mission goal. "
        f"Use markdown formatting with headers, bullet points, and tables where appropriate. "
        f"This should be a real, usable document — not a placeholder."
    )
    return call_agent_llm(
        agent_id, goal, context, instruction,
        max_tokens=2000, temperature=0.5,
    )
