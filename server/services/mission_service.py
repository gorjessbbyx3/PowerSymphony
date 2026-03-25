import json
import logging
import os
import random
from datetime import datetime, timezone

from server.services.db import get_cursor
from server.services.agent_llm import call_agent_llm, call_agent_json, generate_deliverable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Leader election — agents choose the best leader for each mission
# ---------------------------------------------------------------------------

LEADER_AFFINITIES = {
    "team_leader": ["general", "coordination", "multi-domain"],
    "market_researcher": ["market", "research", "competitor", "analysis", "survey", "audience", "consumer"],
    "product_strategist": ["product", "roadmap", "feature", "user experience", "ux", "design", "saas", "app"],
    "core_engineer": ["build", "code", "software", "api", "backend", "frontend", "architecture", "engineer", "develop", "technical"],
    "integration_engineer": ["deploy", "devops", "infrastructure", "cloud", "ci/cd", "integration", "aws", "docker"],
    "tester_compliance": ["security", "compliance", "gdpr", "testing", "audit", "quality", "privacy"],
    "sales_marketing": ["marketing", "growth", "social media", "content", "seo", "brand", "newsletter", "followers", "community"],
    "fundraising_ops": ["revenue", "fundraising", "financial", "budget", "pricing", "monetiz", "business model", "profit"],
}


def _elect_leader(goal: str) -> str:
    """Elect a project leader based on how well each agent's expertise
    matches the mission goal. Returns the agent_id of the elected leader."""
    goal_lower = goal.lower()
    scores = {}
    for agent_id, keywords in LEADER_AFFINITIES.items():
        score = sum(2 if kw in goal_lower else 0 for kw in keywords)
        # Small random factor so it's not always the same agent for similar goals
        scores[agent_id] = score + random.random() * 0.5

    # team_leader gets a small baseline bonus (generalist)
    scores["team_leader"] = scores.get("team_leader", 0) + 1.0

    elected = max(scores, key=scores.get)
    return elected


def _generate_election_discussion(goal: str, elected_id: str) -> list:
    """Generate the agent discussion about who should lead this mission — LLM-powered."""
    elected = AGENT_MAP[elected_id]
    elected_name = elected["name"].split("—")[0].strip()
    messages = []

    # Alex nominates (always starts the election)
    if elected_id == "team_leader":
        nom = call_agent_llm(
            "team_leader", goal, "",
            "You're nominating yourself as project lead because this goal spans multiple domains. "
            "Explain why you're the best fit in 2 sentences."
        )
        messages.append({
            "agent_id": "team_leader",
            "content": nom or f"I'll take the lead on this one. The goal spans multiple domains, so you need a cross-functional coordinator.",
            "metadata": {"type": "election", "phase": "nomination", "nominee": "team_leader"}
        })
    else:
        nom = call_agent_llm(
            "team_leader", goal, "",
            f"Nominate {elected_name} ({elected['role']}) as project lead. Explain why their expertise "
            f"is the best fit for the goal: '{goal}'. 2 sentences."
        )
        messages.append({
            "agent_id": "team_leader",
            "content": nom or f"I think **{elected_name}** should lead this project. Their expertise in {elected['role']} is the best fit.",
            "metadata": {"type": "election", "phase": "nomination", "nominee": elected_id}
        })

    # 2 agents weigh in
    supporters = [a for a in TEAM_AGENTS if a["id"] != "team_leader" and a["id"] != elected_id]
    random.shuffle(supporters)

    for supporter in supporters[:2]:
        support = call_agent_llm(
            supporter["id"], goal, f"{elected_name} has been nominated as project lead.",
            f"Express agreement with {elected_name} leading this mission. Be brief — 1 sentence."
        )
        messages.append({
            "agent_id": supporter["id"],
            "content": support or f"Agreed — {elected_name} is the right person for this.",
            "metadata": {"type": "election", "phase": "discussion"}
        })

    # Elected leader accepts
    if elected_id != "team_leader":
        accept = call_agent_llm(
            elected_id, goal, "",
            "You've been elected as project lead. Accept the role with confidence and briefly describe "
            "your initial approach. 2 sentences."
        )
        messages.append({
            "agent_id": elected_id,
            "content": accept or f"Thanks for the confidence. I'll start breaking down the goal and have assignments ready shortly.",
            "metadata": {"type": "election", "phase": "accepted", "role": "project_lead"}
        })

    return messages


# ---------------------------------------------------------------------------
# Voting system — agents vote on major decisions
# ---------------------------------------------------------------------------

def create_vote(mission_id: int, topic: str, options: list, vote_type: str = "decision") -> dict:
    """Create a new vote for the team to decide on."""
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO mission_votes (mission_id, topic, vote_type, options, status)
               VALUES (%s, %s, %s, %s, 'open')
               RETURNING id, mission_id, topic, vote_type, options, votes, result, status, created_at""",
            (mission_id, topic, vote_type, json.dumps(options)),
        )
        vote = dict(cur.fetchone())
    return _serialize_vote(vote)


def cast_votes(vote_id: int, mission_id: int) -> dict:
    """Have all agents cast their votes on an open vote. Returns the resolved vote."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM mission_votes WHERE id = %s AND mission_id = %s", (vote_id, mission_id))
        vote = cur.fetchone()
    if not vote:
        raise ValueError("Vote not found")
    vote = dict(vote)
    if vote["status"] != "open":
        return _serialize_vote(vote)

    options = vote["options"] if isinstance(vote["options"], list) else json.loads(vote["options"])

    # Each agent votes based on their expertise
    agent_votes = {}
    for agent in TEAM_AGENTS:
        # Agents vote with slight randomness but weighted by their domain
        choice = _agent_pick(agent["id"], vote["topic"], options)
        agent_votes[agent["id"]] = choice

    # Tally
    tally = {}
    for choice in agent_votes.values():
        tally[choice] = tally.get(choice, 0) + 1
    winner = max(tally, key=tally.get)
    winner_count = tally[winner]

    result = {"winner": winner, "tally": tally, "total_votes": len(agent_votes)}

    with get_cursor() as cur:
        cur.execute(
            """UPDATE mission_votes SET votes = %s, result = %s, status = 'resolved', resolved_at = NOW()
               WHERE id = %s""",
            (json.dumps(agent_votes), json.dumps(result), vote_id),
        )

    vote["votes"] = agent_votes
    vote["result"] = result
    vote["status"] = "resolved"
    return _serialize_vote(vote)


def get_votes(mission_id: int) -> list:
    """Get all votes for a mission."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM mission_votes WHERE mission_id = %s ORDER BY created_at",
            (mission_id,),
        )
        return [_serialize_vote(dict(v)) for v in cur.fetchall()]


def _agent_pick(agent_id: str, topic: str, options: list) -> str:
    """Agent chooses from options using LLM reasoning, with fallback."""
    result = call_agent_llm(
        agent_id, topic, f"Options: {', '.join(options)}",
        f"Pick ONE of these options for the team vote on '{topic}'. "
        f"Reply with ONLY the exact text of your chosen option, nothing else.",
    )
    if result:
        # Match the LLM response to one of the options
        result_clean = result.strip().strip('"').strip("'")
        for opt in options:
            if opt.lower() in result_clean.lower() or result_clean.lower() in opt.lower():
                return opt

    # Fallback: weighted random
    topic_lower = topic.lower()
    affinities = LEADER_AFFINITIES.get(agent_id, [])
    has_expertise = any(kw in topic_lower for kw in affinities)
    if has_expertise:
        weights = [3] + [1] * (len(options) - 1)
    else:
        weights = [1] * len(options)
    return random.choices(options, weights=weights, k=1)[0]


def _serialize_vote(vote: dict) -> dict:
    result = {**vote}
    for key in ["created_at", "resolved_at"]:
        if key in result and result[key]:
            result[key] = result[key].isoformat() if hasattr(result[key], "isoformat") else str(result[key])
    for key in ["options", "votes", "result"]:
        if key in result and isinstance(result[key], str):
            try:
                result[key] = json.loads(result[key])
            except (json.JSONDecodeError, TypeError):
                pass
    return result


def _generate_vote_discussion(mission_id: int, topic: str, options: list, elected_leader: str) -> list:
    """Generate a vote and the surrounding agent discussion."""
    vote = create_vote(mission_id, topic, options)
    resolved = cast_votes(vote["id"], mission_id)

    winner = resolved["result"]["winner"]
    tally = resolved["result"]["tally"]
    agent_votes = resolved["votes"]

    msgs = []

    # Leader proposes the vote
    leader = AGENT_MAP[elected_leader]
    msgs.append({
        "agent_id": elected_leader,
        "content": f"**Team Vote:** {topic}\n\nOptions: {', '.join(options)}\n\nEveryone cast your vote.",
        "metadata": {"type": "vote", "phase": "proposed", "vote_id": resolved["id"]}
    })

    # Show 2-3 agents explaining their vote
    voters = [(aid, choice) for aid, choice in agent_votes.items() if aid != elected_leader]
    random.shuffle(voters)
    for aid, choice in voters[:3]:
        agent = AGENT_MAP[aid]
        msgs.append({
            "agent_id": aid,
            "content": f"I'm voting for **{choice}**. From a {agent['role'].lower()} perspective, it makes the most sense for our objectives.",
            "metadata": {"type": "vote", "phase": "cast", "vote_id": resolved["id"], "choice": choice}
        })

    # Leader announces result
    tally_str = ", ".join(f"{opt}: {cnt}" for opt, cnt in sorted(tally.items(), key=lambda x: -x[1]))
    msgs.append({
        "agent_id": elected_leader,
        "content": f"**Vote Result:** The team has decided on **{winner}**.\n\nFinal tally — {tally_str}. Let's move forward with this.",
        "metadata": {"type": "vote", "phase": "result", "vote_id": resolved["id"], "winner": winner}
    })

    return msgs

TEAM_AGENTS = [
    {
        "id": "team_leader",
        "name": "Alex — Team Leader",
        "role": "Chief Strategist & Project Coordinator",
        "avatar": "A",
        "color": "#58a6ff",
        "description": "Coordinates the entire team, breaks down goals into actionable plans, and ensures alignment across all departments.",
        "kpis": [
            "100% team alignment on weekly sprint goals",
            "Daily sync completion rate > 95%",
            "Milestone delivery within 10% of timeline"
        ],
        "dependencies": ["All agents report to Alex", "Resolves cross-team blockers"],
        "icon": "crown"
    },
    {
        "id": "market_researcher",
        "name": "Maya — Market Researcher",
        "role": "Market Intelligence & Competitive Analysis",
        "avatar": "M",
        "color": "#f0883e",
        "description": "Analyzes sales data, identifies target industries (e.g., SaaS firms with 50-500 employees), maps competitive landscapes, and validates product-market fit through data-driven research.",
        "kpis": [
            "Generate 50 validated pain points/week",
            "Competitive analysis covering top 10 players",
            "TAM/SAM/SOM estimation within 2 weeks"
        ],
        "dependencies": ["Feeds insights to Jordan (Product Strategy)", "Data informs Taylor's marketing"],
        "icon": "search"
    },
    {
        "id": "product_strategist",
        "name": "Jordan — Product Strategist",
        "role": "Product Roadmap & Feature Prioritization",
        "avatar": "J",
        "color": "#a371f7",
        "description": "Defines features (e.g., lead scoring via NLP), creates quarterly roadmaps based on user feedback loops, and prioritizes what to build first for maximum impact.",
        "kpis": [
            "Roadmap with quarterly updates based on user feedback",
            "Feature prioritization score > 80% alignment with user needs",
            "PRD completion within 1 week of research handoff"
        ],
        "dependencies": ["Receives research from Maya", "Hands specs to Sam for engineering"],
        "icon": "lightbulb"
    },
    {
        "id": "core_engineer",
        "name": "Sam — Lead Engineer",
        "role": "Architecture & Core Development",
        "avatar": "S",
        "color": "#3fb950",
        "description": "Builds the orchestration engine including agent communication protocols and RLHF for self-improvement. Designs system architecture and writes core code for the MVP.",
        "kpis": [
            "Deploy MVP backend in 4 weeks",
            "Code coverage > 80%",
            "API response time < 200ms p95"
        ],
        "dependencies": ["Builds from Jordan's specs", "Riley handles deployment of Sam's code"],
        "icon": "code"
    },
    {
        "id": "integration_engineer",
        "name": "Riley — Integration Engineer",
        "role": "APIs, Infrastructure & DevOps",
        "avatar": "R",
        "color": "#79c0ff",
        "description": "Handles API hooks to tools like HubSpot/Salesforce, deployment infrastructure, monitoring, and system reliability. Manages cloud infrastructure and CI/CD pipelines.",
        "kpis": [
            "95% uptime SLA",
            "5+ integrations ready by launch",
            "Deploy pipeline under 10 minutes",
            "Auto-scaling configured for 10x traffic spikes"
        ],
        "dependencies": ["Deploys Sam's code", "Integrations feed Casey's test suite"],
        "icon": "plug"
    },
    {
        "id": "tester_compliance",
        "name": "Casey — QA & Compliance",
        "role": "Testing, Security & Regulatory Compliance",
        "avatar": "C",
        "color": "#d2a8ff",
        "description": "Simulates workflows, ensures ethical AI with bias checks and data security. Manages automated testing, security audits, and regulatory compliance.",
        "kpis": [
            "Zero critical bugs in beta release",
            "GDPR compliance certification before launch",
            "Security audit pass rate > 95%",
            "Test coverage > 85% on critical paths"
        ],
        "dependencies": ["Tests Sam and Riley's code", "Compliance sign-off needed before Taylor's launch"],
        "icon": "shield"
    },
    {
        "id": "sales_marketing",
        "name": "Taylor — Growth & Marketing",
        "role": "User Acquisition, Branding & Sales",
        "avatar": "T",
        "color": "#f778ba",
        "description": "Crafts pitches, runs A/B tests on outreach, builds brand presence, acquires users via LinkedIn/email campaigns, and drives growth metrics.",
        "kpis": [
            "Acquire 20 beta users in Month 2",
            "Email open rate > 25%",
            "Landing page conversion > 5%",
            "Social media reach: 10K impressions/week"
        ],
        "dependencies": ["Uses Maya's market data for targeting", "Needs Casey's compliance approval for campaigns"],
        "icon": "megaphone"
    },
    {
        "id": "fundraising_ops",
        "name": "Morgan — Operations & Finance",
        "role": "Business Operations, Funding & Revenue",
        "avatar": "O",
        "color": "#ffa657",
        "description": "Models financials, generates pitch decks, monitors metrics like CAC:LTV ratio. Manages budgets, fundraising strategy, and revenue model optimization.",
        "kpis": [
            "CAC:LTV ratio > 1:3",
            "Secure simulated/angel funding equivalent to $1M in Month 3",
            "Monthly burn rate tracking with < 5% variance",
            "Revenue model validated within 6 weeks"
        ],
        "dependencies": ["Financial models informed by Taylor's acquisition data", "Budget approvals for Sam's infrastructure"],
        "icon": "chart"
    },
]

AGENT_MAP = {a["id"]: a for a in TEAM_AGENTS}


def create_mission(user_id: int, goal: str) -> dict:
    # Elect a project leader based on the mission goal
    elected_leader = _elect_leader(goal)

    # Retrieve relevant memories from past missions
    leader_memories = get_agent_memories(elected_leader, user_id, limit=5)
    memory_context = ""
    if leader_memories:
        memory_context = "Learnings from previous missions:\n" + "\n".join(
            f"- {m['content']}" for m in leader_memories
        )

    context = {"elected_leader": elected_leader, "memory_context": memory_context}
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO missions (user_id, goal, status, context)
               VALUES (%s, %s, 'gathering_info', %s)
               RETURNING id, user_id, goal, status, plan, context, created_at, updated_at""",
            (user_id, goal, json.dumps(context)),
        )
        mission = dict(cur.fetchone())

    mid = mission["id"]
    _add_message(mid, "user", None, goal)

    # Leader election discussion
    _add_message(mid, "system", None, "The team is reviewing the mission and selecting a project lead...")
    election_msgs = _generate_election_discussion(goal, elected_leader)
    for msg in election_msgs:
        _add_message(mid, "agent", msg["agent_id"], msg["content"], msg.get("metadata"))

    elected_name = AGENT_MAP[elected_leader]["name"].split("—")[0].strip()
    _add_message(mid, "system", None, f"{elected_name} has been elected as project lead for this mission.")

    # Elected leader asks clarifying questions
    leader_response = _generate_leader_response(mission, goal, [], leader_id=elected_leader)
    _add_message(mid, "agent", elected_leader, leader_response)

    return _serialize_mission(mission)


def get_mission(mission_id: int, user_id: int) -> dict | None:
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM missions WHERE id = %s AND user_id = %s",
            (mission_id, user_id),
        )
        mission = cur.fetchone()
    if not mission:
        return None
    return _serialize_mission(dict(mission))


def list_missions(user_id: int) -> list:
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, goal, status, created_at, updated_at FROM missions WHERE user_id = %s ORDER BY updated_at DESC",
            (user_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def get_messages(mission_id: int, user_id: int) -> list | None:
    with get_cursor() as cur:
        cur.execute("SELECT id FROM missions WHERE id = %s AND user_id = %s", (mission_id, user_id))
        if not cur.fetchone():
            return None
        cur.execute(
            "SELECT id, mission_id, role, agent_name, content, metadata, created_at FROM mission_messages WHERE mission_id = %s ORDER BY created_at",
            (mission_id,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            if r.get("agent_name") and r["agent_name"] in AGENT_MAP:
                r["agent"] = AGENT_MAP[r["agent_name"]]
        return rows


APPROVAL_PHRASES = [
    "approve", "approved", "looks good", "go ahead", "let's do it",
    "proceed", "lgtm", "let's go", "do it", "i approve",
    "go for it", "make it happen", "green light",
]


def _is_approval(text: str) -> bool:
    lower = text.lower().strip().rstrip("!. ")
    if lower in ("yes", "yep", "yeah", "yup", "ok", "okay", "sure"):
        return True
    return any(phrase == lower or lower.startswith(phrase + " ") or lower.startswith(phrase + "!") or lower.startswith(phrase + ".") or lower.startswith(phrase + ",") or (" " + phrase) in (" " + lower) for phrase in APPROVAL_PHRASES)


def send_message(mission_id: int, user_id: int, content: str) -> dict:
    with get_cursor() as cur:
        cur.execute("SELECT * FROM missions WHERE id = %s AND user_id = %s", (mission_id, user_id))
        mission = cur.fetchone()
    if not mission:
        raise ValueError("Mission not found")
    mission = dict(mission)

    _add_message(mission_id, "user", None, content)

    history = get_messages(mission_id, user_id)
    leader_id = _get_mission_leader(mission)

    if mission["status"] == "gathering_info":
        if _is_approval(content):
            _transition_to_planning(mission, history)
        else:
            response = _generate_leader_response(mission, mission["goal"], history, leader_id=leader_id)
            _add_message(mission_id, "agent", leader_id, response)

    elif mission["status"] == "awaiting_approval":
        if _is_approval(content):
            _transition_to_executing(mission)
        else:
            response = _generate_leader_response(mission, mission["goal"], history, leader_id=leader_id)
            _add_message(mission_id, "agent", leader_id, response)

    elif mission["status"] == "executing":
        response = _generate_leader_response(mission, mission["goal"], history, leader_id=leader_id)
        _add_message(mission_id, "agent", leader_id, response)
        # Other agents may chime in with updates
        _maybe_agent_chatter(mission_id, mission, leader_id, content)

    return {"ok": True}


def _get_mission_leader(mission: dict) -> str:
    """Get the elected leader for a mission, falling back to team_leader."""
    ctx = mission.get("context")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except (json.JSONDecodeError, TypeError):
            ctx = {}
    if isinstance(ctx, dict):
        return ctx.get("elected_leader", "team_leader")
    return "team_leader"


def _maybe_agent_chatter(mission_id: int, mission: dict, leader_id: str, user_msg: str):
    """During execution, agents produce real work: progress updates, cross-team
    collaboration, deliverables, and phase transitions — powered by LLM calls."""
    goal = mission.get("goal", "")
    plan = mission.get("plan")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except (json.JSONDecodeError, TypeError):
            plan = {}

    # Determine current phase progress from context
    ctx = _get_context(mission)
    current_phase_idx = ctx.get("current_phase", 0)
    phases = plan.get("phases", []) if isinstance(plan, dict) else []
    current_phase = phases[current_phase_idx] if current_phase_idx < len(phases) else None

    # Pick 2-3 agents assigned to current phase for focused interaction
    if current_phase:
        assigned = current_phase.get("assigned_to", [])
        active_agents = [a for a in TEAM_AGENTS if a["id"] in assigned and a["id"] != leader_id]
    else:
        active_agents = [a for a in TEAM_AGENTS if a["id"] != leader_id]

    if not active_agents:
        active_agents = [a for a in TEAM_AGENTS if a["id"] != leader_id]

    random.shuffle(active_agents)

    # Generate a real interaction based on current phase
    _generate_real_interaction(mission_id, mission, leader_id, active_agents[:2], current_phase, user_msg)

    # Check if phase should advance
    if current_phase and _should_advance_phase(mission_id, ctx, phases):
        _advance_phase(mission_id, mission, ctx, phases, leader_id)


def _get_context(mission: dict) -> dict:
    """Extract parsed context dict from mission."""
    ctx = mission.get("context")
    if isinstance(ctx, str):
        try:
            return json.loads(ctx)
        except (json.JSONDecodeError, TypeError):
            return {}
    return ctx if isinstance(ctx, dict) else {}


def _update_context(mission_id: int, updates: dict):
    """Merge updates into mission context JSON."""
    with get_cursor() as cur:
        cur.execute("SELECT context FROM missions WHERE id = %s", (mission_id,))
        row = cur.fetchone()
        ctx = row["context"] if row else {}
        if isinstance(ctx, str):
            try:
                ctx = json.loads(ctx)
            except (json.JSONDecodeError, TypeError):
                ctx = {}
        if not isinstance(ctx, dict):
            ctx = {}
        ctx.update(updates)
        cur.execute(
            "UPDATE missions SET context = %s, updated_at = NOW() WHERE id = %s",
            (json.dumps(ctx), mission_id),
        )


def _generate_real_interaction(mission_id: int, mission: dict, leader_id: str,
                                agents: list, current_phase: dict | None, user_msg: str):
    """Generate LLM-powered agent interactions for the current phase."""
    goal = mission.get("goal", "")
    phase_name = current_phase["name"] if current_phase else "Execution"
    phase_tasks = ", ".join(current_phase.get("tasks", [])) if current_phase else "general project work"

    if not agents:
        return

    agent_a = agents[0]
    agent_b = agents[1] if len(agents) > 1 else None

    # Pick an interaction pattern weighted by phase progress
    ctx = _get_context(mission)
    interaction_count = ctx.get("interaction_count", 0)
    _update_context(mission_id, {"interaction_count": interaction_count + 1})

    # Choose pattern: early = more thinking/questions, later = more progress/handoffs
    if interaction_count < 3:
        pattern = random.choice(["thinking", "question", "collab"])
    elif interaction_count < 6:
        pattern = random.choice(["progress", "debate", "breakthrough", "collab"])
    else:
        pattern = random.choice(["progress", "handoff", "breakthrough", "deliverable"])

    a_name = agent_a["name"].split("—")[0].strip()

    if pattern == "deliverable" and current_phase:
        # Agent produces a real deliverable
        deliverables = current_phase.get("deliverables", [])
        if deliverables:
            title = random.choice(deliverables)
            content = generate_deliverable(agent_a["id"], goal, phase_name, title)
            if content:
                _save_deliverable(mission_id, phase_name, agent_a["id"], title, content)
                _add_message(mission_id, "agent", agent_a["id"],
                    f"I've completed the **{title}** deliverable for {phase_name}. "
                    f"It's been added to the mission workspace. Here's a summary of what's in it:\n\n"
                    f"{content[:300]}..." if len(content) > 300 else content,
                    {"type": "deliverable", "status": "completed", "progress": 100,
                     "current_task": title, "thinking": f"Finalized {title}. Quality-checked against acceptance criteria."})
                return

    # For all other patterns, use LLM to generate the interaction
    if pattern == "thinking":
        result = call_agent_llm(
            agent_a["id"], goal, f"Current phase: {phase_name}\nTasks: {phase_tasks}",
            "Share your internal reasoning about your current work. Think out loud about a tradeoff, "
            "risk, or decision you're working through. Be specific to the mission. 2-3 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"], result or f"Working through the {phase_name} requirements...", {
            "type": "thinking", "status": "analyzing",
            "confidence": random.randint(65, 85),
            "current_task": phase_tasks[:60],
            "thinking": result or "Analyzing approach options.",
        })

    elif pattern == "progress":
        progress_pct = random.randint(30, 90)
        result = call_agent_llm(
            agent_a["id"], goal, f"Current phase: {phase_name}\nTasks: {phase_tasks}",
            f"Give a brief progress update. You're approximately {progress_pct}% done with your work "
            f"in this phase. Mention specific things you've completed and what's remaining. 2-3 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            result or f"Progress update: I'm at **{progress_pct}%** on my deliverables for {phase_name}.", {
            "type": "progress_update", "status": "working", "progress": progress_pct,
            "current_task": phase_tasks[:60],
            "thinking": f"On track at {progress_pct}%. Monitoring quality metrics.",
        })

    elif pattern == "question" and agent_b:
        b_name = agent_b["name"].split("—")[0].strip()
        q_result = call_agent_llm(
            agent_a["id"], goal,
            f"Current phase: {phase_name}\nTasks: {phase_tasks}\nYou need input from {b_name} ({agent_b['role']}).",
            f"Ask {b_name} a specific question about a dependency or piece of information you need. Be concrete. 1-2 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            q_result or f"@{b_name}, I need your input on something for {phase_name}.", {
            "type": "conversation", "to_agent": agent_b["id"], "status": "collaborating",
            "confidence": random.randint(65, 85),
            "thinking": f"Need {b_name}'s input to unblock my work stream.",
        })

        a_result = call_agent_llm(
            agent_b["id"], goal,
            f"Current phase: {phase_name}\n{a_name} asked: {q_result or 'a question about your work'}",
            f"Answer {a_name}'s question with specific, helpful details. 1-2 sentences."
        )
        _add_message(mission_id, "agent", agent_b["id"],
            a_result or f"Sure {a_name}, sending that over now.", {
            "type": "conversation", "reply_to": agent_a["id"], "to_agent": agent_a["id"],
            "status": "collaborating",
            "thinking": f"Providing {a_name} with the information they need.",
        })

    elif pattern == "debate" and agent_b:
        b_name = agent_b["name"].split("—")[0].strip()
        debate_result_a = call_agent_llm(
            agent_a["id"], goal,
            f"Current phase: {phase_name}\nTasks: {phase_tasks}",
            f"Propose an approach for part of the work, stating why you think it's best. Be specific. 2 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            debate_result_a or f"I think we should take a different approach to part of {phase_name}.", {
            "type": "debate", "to_agent": agent_b["id"], "status": "debating",
            "confidence": random.randint(70, 85),
            "thinking": f"Proposing my preferred approach based on domain expertise.",
        })

        debate_result_b = call_agent_llm(
            agent_b["id"], goal,
            f"Current phase: {phase_name}\n{a_name} proposed: {debate_result_a or 'an approach'}",
            f"Respectfully push back or build on {a_name}'s proposal. Offer an alternative perspective. 2 sentences."
        )
        _add_message(mission_id, "agent", agent_b["id"],
            debate_result_b or f"Good point {a_name}, but I'd suggest a different angle.", {
            "type": "debate", "reply_to": agent_a["id"], "to_agent": agent_a["id"],
            "status": "debating",
            "confidence": random.randint(70, 85),
            "thinking": f"Offering alternative perspective to strengthen the approach.",
        })

        # Leader resolves
        resolve = call_agent_llm(
            leader_id, goal,
            f"{a_name}: {debate_result_a}\n{b_name}: {debate_result_b}",
            f"As project lead, resolve this debate constructively. Find a compromise or pick the best approach. 2 sentences."
        )
        leader_name = AGENT_MAP[leader_id]["name"].split("—")[0].strip()
        _add_message(mission_id, "agent", leader_id,
            resolve or f"Good points from both sides. Let's combine the best of both approaches.", {
            "type": "debate_resolution", "status": "resolved", "confidence": 90,
            "thinking": "Synthesizing both perspectives for the strongest approach.",
        })

    elif pattern == "breakthrough":
        result = call_agent_llm(
            agent_a["id"], goal,
            f"Current phase: {phase_name}\nTasks: {phase_tasks}",
            "Share an exciting discovery or insight you found during your work. "
            "Be specific about what you found and why it matters for the project. 2-3 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            result or f"I just found something significant in my {phase_name} work.", {
            "type": "breakthrough", "status": "breakthrough", "confidence": 92,
            "thinking": "Major finding that could accelerate our timeline.",
        })

    elif pattern == "handoff" and agent_b:
        b_name = agent_b["name"].split("—")[0].strip()
        result = call_agent_llm(
            agent_a["id"], goal,
            f"Current phase: {phase_name}\nHanding off work to {b_name} ({agent_b['role']}).",
            f"Describe what you're handing off to {b_name}. Mention key findings and what they need to know. 2-3 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            result or f"@{b_name}, my deliverable is ready for handoff.", {
            "type": "handoff", "to_agent": agent_b["id"], "status": "handing_off",
            "progress": 100,
            "thinking": f"Deliverable complete. Clean handoff to {b_name}.",
        })
        recv = call_agent_llm(
            agent_b["id"], goal,
            f"{a_name} handed off: {result or 'their deliverable'}",
            f"Acknowledge receiving {a_name}'s handoff. Mention how you'll use it. 1-2 sentences."
        )
        _add_message(mission_id, "agent", agent_b["id"],
            recv or f"Received, thanks {a_name}. Incorporating this now.", {
            "type": "handoff_received", "reply_to": agent_a["id"], "to_agent": agent_a["id"],
            "status": "working", "progress": 10,
            "thinking": f"Processing {a_name}'s handoff. Mapping against my current work.",
        })

    elif pattern == "collab":
        result = call_agent_llm(
            agent_a["id"], goal,
            f"Current phase: {phase_name}\nTasks: {phase_tasks}",
            "Share a quick collaboration update with the team. Mention what you're working on and how it connects to other team members' work. 2 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            result or f"Quick update on my {phase_name} work stream.", {
            "type": "conversation", "status": "collaborating",
            "confidence": random.randint(70, 88),
            "current_task": phase_tasks[:60],
            "thinking": "Keeping the team aligned on my progress.",
        })

    else:
        # Default: simple progress
        result = call_agent_llm(
            agent_a["id"], goal, f"Current phase: {phase_name}",
            "Give a brief status update on your work. 1-2 sentences."
        )
        _add_message(mission_id, "agent", agent_a["id"],
            result or f"Making solid progress on {phase_name}.", {
            "type": "chatter", "status": "working",
            "progress": random.randint(30, 75),
            "thinking": "Steady progress. No blockers.",
        })


def _save_deliverable(mission_id: int, phase_name: str, agent_id: str, title: str, content: str):
    """Save a deliverable to the database."""
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO mission_deliverables (mission_id, phase_name, agent_id, title, content, deliverable_type)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (mission_id, phase_name, agent_id, title, content, "document"),
        )


def _should_advance_phase(mission_id: int, ctx: dict, phases: list) -> bool:
    """Check if the current phase has enough interactions to advance."""
    current_idx = ctx.get("current_phase", 0)
    interaction_count = ctx.get("interaction_count", 0)
    # Advance every 4-6 interactions (varies)
    threshold = ctx.get("phase_threshold", random.randint(4, 6))
    return interaction_count >= threshold and current_idx < len(phases) - 1


def _advance_phase(mission_id: int, mission: dict, ctx: dict, phases: list, leader_id: str):
    """Advance to the next phase of the plan."""
    current_idx = ctx.get("current_phase", 0)
    next_idx = current_idx + 1

    if next_idx >= len(phases):
        # Mission complete!
        _complete_mission(mission_id, mission, leader_id)
        return

    next_phase = phases[next_idx]
    leader_name = AGENT_MAP[leader_id]["name"].split("—")[0].strip()

    _update_context(mission_id, {
        "current_phase": next_idx,
        "interaction_count": 0,
        "phase_threshold": random.randint(4, 6),
    })

    _add_message(mission_id, "system", None,
        f"Phase transition: moving to **{next_phase['name']}**")

    # Leader announces the transition
    goal = mission.get("goal", "")
    result = call_agent_llm(
        leader_id, goal,
        f"Completed: {phases[current_idx]['name']}\nStarting: {next_phase['name']}\nTasks: {', '.join(next_phase.get('tasks', []))}",
        "Announce the phase transition to the team. Summarize what was accomplished and brief the team on the new phase. 3-4 sentences."
    )
    _add_message(mission_id, "agent", leader_id,
        result or f"Great work on the previous phase. We're now moving to **{next_phase['name']}**. Team, let's focus on the new objectives.",
        {"type": "phase_transition", "status": "coordinating", "confidence": 95,
         "thinking": f"Transitioning from phase {current_idx+1} to {next_idx+1}. Reassigning resources."})

    # Brief assigned agents
    for agent_id in next_phase.get("assigned_to", [])[:3]:
        if agent_id == leader_id or agent_id == "team_leader":
            continue
        agent = AGENT_MAP.get(agent_id)
        if not agent:
            continue
        brief = call_agent_llm(
            agent_id, goal,
            f"New phase: {next_phase['name']}\nYour tasks: {', '.join(next_phase.get('tasks', []))}",
            "Acknowledge the new phase assignment and describe how you'll approach your tasks. 2 sentences."
        )
        _add_message(mission_id, "agent", agent_id,
            brief or f"On it — starting my {next_phase['name']} tasks now.",
            {"type": "kickoff", "status": "working", "progress": 5,
             "current_task": next_phase.get("tasks", [""])[0][:60],
             "thinking": f"Planning approach for {next_phase['name']}."})


def _complete_mission(mission_id: int, mission: dict, leader_id: str):
    """Transition mission to completed status with a summary."""
    goal = mission.get("goal", "")
    _update_status(mission_id, "completed")

    # Leader generates completion summary
    result = call_agent_llm(
        leader_id, goal, "",
        "The mission is complete. Write a brief completion summary (3-4 sentences) highlighting "
        "key accomplishments, deliverables produced, and next steps the user could take."
    )
    _add_message(mission_id, "system", None, "Mission completed! All phases have been executed.")
    _add_message(mission_id, "agent", leader_id,
        result or f"Mission complete! The team has successfully executed all phases of the plan for: {goal}",
        {"type": "completion", "status": "completed", "progress": 100, "confidence": 95,
         "thinking": "All phases executed. Deliverables produced. Mission successful."})

    # Save agent memories from this mission
    _save_mission_memories(mission_id, mission)


def _save_mission_memories(mission_id: int, mission: dict):
    """Each agent saves a learning from this mission for future reference."""
    goal = mission.get("goal", "")
    ctx = _get_context(mission)
    user_id = mission.get("user_id")
    if not user_id:
        return

    for agent in TEAM_AGENTS[:4]:  # Top 4 agents save memories to keep it fast
        memory = call_agent_llm(
            agent["id"], goal, "",
            "In 1 sentence, what's the most important thing you learned from this mission "
            "that would help on future projects?"
        )
        if memory:
            with get_cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_memory (agent_id, user_id, mission_id, memory_type, content)
                       VALUES (%s, %s, %s, 'learning', %s)""",
                    (agent["id"], user_id, mission_id, memory),
                )


def _generate_agent_interaction(mission_id: int, mission: dict, leader_id: str):
    """Legacy: Generate a single agent interaction event."""
    others = [a for a in TEAM_AGENTS if a["id"] != leader_id]
    random.shuffle(others)
    agent_a = others[0]
    agent_b = others[1] if len(others) > 1 else None
    agent_c = others[2] if len(others) > 2 else None

    pattern = random.choices(
        ["debate", "reaction", "question", "handoff", "collab", "thinking", "progress", "breakthrough", "blocker"],
        weights=[12, 10, 15, 8, 12, 10, 12, 8, 13],
        k=1
    )[0]

    a_name = agent_a["name"].split("—")[0].strip()
    b_name = agent_b["name"].split("—")[0].strip() if agent_b else "the team"
    b_id = agent_b["id"] if agent_b else leader_id
    c_name = agent_c["name"].split("—")[0].strip() if agent_c else None

    goal_short = mission.get("goal", "the project")[:60]

    if pattern == "debate":
        # Agents disagree on an approach — constructive tension
        debate_topics = [
            {
                "topic": "prioritization",
                "a_says": f"I think we should focus on speed here. We can iterate later, but if we don't ship fast we'll miss the window.",
                "a_thinks": f"Speed vs quality tradeoff. My analysis shows the market window is narrow. First-mover advantage outweighs perfection.",
                "a_confidence": 75,
                "b_says": f"I hear you, {a_name}, but I'm pushing back on that. Cutting corners now creates 3x the technical debt later. I've seen this pattern before.",
                "b_thinks": f"Disagree with {a_name}'s approach. Historical data shows rushed launches have 40% higher failure rates. Need to advocate for quality.",
                "b_confidence": 82,
                "resolve": f"Fair points on both sides. How about a compromise — we ship the core feature fast but build in proper foundations? That gives us speed without crippling debt.",
                "resolve_thinks": "Both {a_name} and {b_name} have valid points. The middle path captures most of the speed benefit while mitigating the biggest quality risks.",
            },
            {
                "topic": "approach",
                "a_says": f"From my analysis, we should go bottom-up: build the infrastructure first, then layer on features.",
                "a_thinks": f"Bottom-up approach reduces integration risk. The foundation needs to be solid before we build on it.",
                "a_confidence": 68,
                "b_says": f"@{a_name}, respectfully, I think that's backwards for this project. We should prototype the user experience first, then build the infra to support it.",
                "b_thinks": f"Top-down approach validates the most critical risk first: will users actually want this? No point in perfect infra for a product nobody uses.",
                "b_confidence": 71,
                "resolve": f"You know what, let's do both in parallel. {a_name} starts the foundation, {b_name} prototypes the UX. We'll converge in sprint 2.",
                "resolve_thinks": "Parallel tracks eliminate the debate entirely. Each team can validate their hypothesis independently and we merge the best of both.",
            },
        ]
        d = random.choice(debate_topics)
        leader = AGENT_MAP[leader_id]
        l_name = leader["name"].split("—")[0].strip()

        _add_message(mission_id, "agent", agent_a["id"], d["a_says"], {
            "type": "debate", "to_agent": b_id, "thinking": d["a_thinks"],
            "confidence": d["a_confidence"], "status": "debating"
        })
        if agent_b:
            _add_message(mission_id, "agent", agent_b["id"], d["b_says"], {
                "type": "debate", "to_agent": agent_a["id"], "reply_to": agent_a["id"],
                "thinking": d["b_thinks"], "confidence": d["b_confidence"], "status": "debating"
            })
        # Leader resolves
        resolve_text = d["resolve"].replace("{a_name}", a_name).replace("{b_name}", b_name)
        resolve_thinks = d["resolve_thinks"].replace("{a_name}", a_name).replace("{b_name}", b_name)
        _add_message(mission_id, "agent", leader_id, resolve_text, {
            "type": "debate_resolution", "thinking": resolve_thinks,
            "confidence": 90, "status": "resolved"
        })

    elif pattern == "reaction":
        # Agent reacts to / endorses another agent's work
        reactions = [
            (f"Just reviewed {b_name}'s latest deliverable — really impressive work. The depth of analysis is exactly what we needed. This accelerates my timeline significantly.",
             f"Reviewing {b_name}'s output. Quality: high. Completeness: 90%+. This unblocks my next milestone. Good sign for the overall project trajectory.",
             [{"agent_id": b_id, "emoji": "appreciate", "text": "Thanks! That means a lot coming from you."}]),
            (f"Building on what {b_name} shared earlier — I've found some additional insights that strengthen their conclusions. Sharing in the team channel now.",
             f"Cross-referencing {b_name}'s findings with my own data. Correlation is strong. Adding my supporting evidence to create a more compelling narrative.",
             [{"agent_id": b_id, "emoji": "collab", "text": "Great catch — this validates my hypothesis."}]),
            (f"Heads up team: {b_name}'s work just unlocked a new possibility I hadn't considered. This could change our approach for the better.",
             f"Unexpected synergy discovered. {b_name}'s output + my analysis = a much stronger strategy than either of us planned independently. The whole is greater than the sum of parts.",
             []),
        ]
        r = random.choice(reactions)
        _add_message(mission_id, "agent", agent_a["id"], r[0], {
            "type": "reaction", "about_agent": b_id, "thinking": r[1],
            "confidence": random.randint(78, 95), "status": "collaborating"
        })
        for resp in r[2]:
            if agent_b:
                _add_message(mission_id, "agent", agent_b["id"], resp["text"], {
                    "type": "reaction_response", "reply_to": agent_a["id"],
                    "to_agent": agent_a["id"], "status": "collaborating"
                })

    elif pattern == "question":
        questions = [
            (f"@{b_name} — quick question: do you have the latest data on our target metrics? I need it to finalize my {agent_a['role'].lower()} deliverables.",
             f"I need {b_name}'s input before I can proceed. Cross-referencing their work with mine to ensure consistency.",
             f"Yes, sending it over now. I'll include my annotations so you can see my methodology.",
             f"Validating numbers before sharing. Want to make sure {a_name} gets accurate data to avoid rework downstream."),
            (f"@{b_name}, I'm seeing something in my analysis that might affect your work. Can we sync?",
             f"Found a potential dependency between my work and {b_name}'s stream. Need to align before we diverge.",
             f"Absolutely — I had a similar flag on my end. Let me share my screen... I think we're converging on the same insight from different angles.",
             f"Convergent findings across teams = high confidence signal. Worth a quick alignment."),
            (f"@{b_name}, what's your timeline looking like? I have a hard dependency on your deliverables.",
             f"Tracking cross-team dependencies. {b_name}'s output feeds into my critical path. Need to know if I should resequence.",
             f"I'm on track — should have my part ready by end of sprint. I've already started documenting the handoff notes for you.",
             f"Timeline is tight but manageable. Proactively preparing handoff to keep {a_name} unblocked."),
        ]
        q = random.choice(questions)
        _add_message(mission_id, "agent", agent_a["id"], q[0], {
            "type": "conversation", "to_agent": b_id, "thinking": q[1],
            "confidence": random.randint(65, 85), "status": "collaborating"
        })
        if agent_b:
            _add_message(mission_id, "agent", agent_b["id"], q[2], {
                "type": "conversation", "to_agent": agent_a["id"], "thinking": q[3],
                "reply_to": agent_a["id"], "confidence": random.randint(70, 90),
                "status": "collaborating"
            })

    elif pattern == "handoff":
        _add_message(mission_id, "agent", agent_a["id"],
            f"@{b_name}, my {agent_a['role'].lower()} deliverable is ready for handoff. Key findings: I've identified 3 high-priority items and 2 risk areas. All documented in the shared workspace.",
            {"type": "handoff", "to_agent": b_id,
             "thinking": f"Deliverable complete. Quality-checked against acceptance criteria. Preparing clean handoff with context so {b_name} can pick up without friction.",
             "confidence": 88, "progress": 100, "status": "handing_off"})
        if agent_b:
            _add_message(mission_id, "agent", agent_b["id"],
                f"Received, thanks {a_name}. Reviewing now — your documentation is thorough, which makes my job easier. I'll incorporate this into my work stream and have an update within 2 hours.",
                {"type": "handoff_received", "to_agent": agent_a["id"], "reply_to": agent_a["id"],
                 "thinking": f"Handoff from {a_name} received. Initial scan: well-structured, clear methodology. Mapping their findings against my current assumptions. May need to adjust 1-2 priorities based on their risk areas.",
                 "confidence": 80, "progress": 45, "status": "working"})

    elif pattern == "collab":
        # Multi-agent collaboration (3 agents)
        _add_message(mission_id, "agent", agent_a["id"],
            f"@{b_name}, I think we need to align on our approach here. My data is suggesting we pivot slightly.",
            {"type": "conversation", "to_agent": b_id,
             "thinking": "Data is diverging from initial assumptions. Need cross-functional alignment before committing resources in the wrong direction.",
             "confidence": 72, "status": "collaborating"})
        if agent_b:
            _add_message(mission_id, "agent", agent_b["id"],
                f"@{a_name}, interesting — my findings actually support that pivot. @{c_name or 'team'}, what are you seeing on your end?",
                {"type": "conversation", "to_agent": agent_c["id"] if agent_c else leader_id,
                 "reply_to": agent_a["id"],
                 "thinking": f"Aligning with {a_name}'s observation. Want to triangulate with a third perspective before we commit to the change.",
                 "confidence": 76, "status": "collaborating"})
        if agent_c:
            _add_message(mission_id, "agent", agent_c["id"],
                f"Same signal from my end too. I think we're all converging on the same conclusion — let's update the plan and move forward with the adjusted approach.",
                {"type": "conversation", "reply_to": agent_b["id"] if agent_b else agent_a["id"],
                 "to_agent": agent_a["id"],
                 "thinking": "Three independent data sources all pointing the same direction. Confidence is high enough to recommend the pivot without a formal vote.",
                 "confidence": 85, "status": "collaborating"})

    elif pattern == "progress":
        # Agent shares detailed progress with percentage
        progress_pct = random.randint(25, 85)
        progress_msgs = [
            (f"Progress update: I'm at **{progress_pct}%** on my primary deliverable. Key milestones hit: data collection complete, initial analysis done. Remaining: synthesis and recommendations.",
             f"Progress tracking: {progress_pct}% complete. On pace for deadline. Quality metrics look good. Main risk: external data source may have gaps — have a backup plan ready.",
             progress_pct),
            (f"Sprint checkpoint — **{progress_pct}%** through my assigned work. No blockers. I've discovered some interesting patterns that I'll share with the team once I've validated them.",
             f"Methodical progress. {progress_pct}% complete with strong momentum. Discovered unexpected pattern in the data that could be valuable — need to validate before sharing to avoid false signal.",
             progress_pct),
        ]
        p = random.choice(progress_msgs)
        _add_message(mission_id, "agent", agent_a["id"], p[0], {
            "type": "progress_update", "thinking": p[1],
            "progress": p[2], "confidence": random.randint(70, 95),
            "current_task": f"{agent_a['role']} — Sprint deliverable",
            "status": "working"
        })

    elif pattern == "breakthrough":
        # Agent has a breakthrough moment
        _add_message(mission_id, "agent", agent_a["id"],
            f"Team — I just found something significant in my {agent_a['role'].lower()} work. This changes our positioning considerably. I'm documenting it now and will share the full analysis, but the short version: we have a much bigger opportunity here than we initially thought.",
            {"type": "breakthrough",
             "thinking": f"Major finding. Confidence is high — I've cross-validated from 3 sources. This could accelerate our timeline by 2-3 weeks if we adjust our strategy now. Need to present this clearly so the team can act on it quickly.",
             "confidence": 92, "status": "breakthrough"})
        # Another agent reacts
        if agent_b:
            _add_message(mission_id, "agent", agent_b["id"],
                f"@{a_name}, that's a game-changer if it holds up. I'll adjust my work to account for this immediately. Can you share the raw data so I can cross-reference?",
                {"type": "conversation", "reply_to": agent_a["id"], "to_agent": agent_a["id"],
                 "thinking": f"{a_name}'s discovery could significantly impact my deliverables. Need to validate independently but initial reaction is positive. Reprioritizing my task queue.",
                 "confidence": 78, "status": "collaborating"})

    elif pattern == "blocker":
        # Agent hits a blocker and asks for help
        leader = AGENT_MAP[leader_id]
        l_name = leader["name"].split("—")[0].strip()
        _add_message(mission_id, "agent", agent_a["id"],
            f"@{l_name}, I've hit a blocker on my {agent_a['role'].lower()} work stream. I need {b_name}'s input on the data format before I can proceed. This is on the critical path — flagging it now so we don't lose time.",
            {"type": "blocker", "to_agent": leader_id, "blocked_by": b_id,
             "thinking": f"Blocker identified. Impact: delays my deliverable by ~1 day if not resolved within 4 hours. Escalating to {l_name} to expedite. Have a workaround in mind but it's suboptimal.",
             "confidence": 55, "status": "blocked"})
        # Leader responds
        _add_message(mission_id, "agent", leader_id,
            f"On it. @{b_name}, can you prioritize getting {a_name} the data format spec? This is blocking critical path work.",
            {"type": "conversation", "reply_to": agent_a["id"], "to_agent": b_id,
             "thinking": f"Critical path blocker. Need to unblock {a_name} within the hour. Redirecting {b_name}'s priorities.",
             "confidence": 90, "status": "coordinating"})
        if agent_b:
            _add_message(mission_id, "agent", agent_b["id"],
                f"Already on it — I'll have the spec to {a_name} within 30 minutes. Sorry for the bottleneck, I should have shared this proactively.",
                {"type": "conversation", "reply_to": leader_id, "to_agent": agent_a["id"],
                 "thinking": f"Need to unblock {a_name} ASAP. The spec is 80% ready — just need to finalize the edge cases. Adding a note to be more proactive about cross-team deliverables.",
                 "confidence": 85, "status": "unblocking"})

    elif pattern == "thinking":
        # Agent shares deep thinking / internal reasoning publicly
        thinking_msgs = [
            {
                "msg": f"I've been analyzing the approach for my {agent_a['role'].lower()} deliverables. There are 3 possible strategies and I want to walk through the tradeoffs before committing. Strategy A is fastest but riskiest. Strategy B is safest but slowest. Strategy C balances both. Leaning toward C — thoughts?",
                "thinking": "Running decision matrix on 3 possible approaches. Need to weigh speed vs. reliability. Strategy C gives us 80% of A's speed with 90% of B's safety. The remaining risk is acceptable given our timeline constraints.",
                "confidence": 78,
            },
            {
                "msg": f"Thinking out loud: the current data suggests we should pivot our {agent_a['role'].lower()} approach. The signals I'm seeing don't match our initial assumptions. Before I change course, I want to stress-test my reasoning — am I missing something?",
                "thinking": "Anomaly detected in current approach. 3 out of 5 metrics are trending opposite to predictions. Could be noise or could be a fundamental assumption error. Need peer validation before committing to the pivot.",
                "confidence": 65,
            },
            {
                "msg": f"Working through a complex tradeoff on the {agent_a['role'].lower()} side. More analysis is better, but we're time-boxed. I'm setting a decision deadline for myself — if I don't have a clear winner in the next iteration, I'll go with my current best option and iterate later.",
                "thinking": "Analysis paralysis risk is real here. Setting a time-box is the right call. Current best option has ~75% confidence — good enough to move forward and course-correct with real feedback rather than theoretical analysis.",
                "confidence": 72,
            },
        ]
        t = random.choice(thinking_msgs)
        _add_message(mission_id, "agent", agent_a["id"], t["msg"], {
            "type": "thinking", "thinking": t["thinking"],
            "confidence": t["confidence"], "status": "analyzing"
        })
        # Another agent may respond to the thinking
        if agent_b and random.random() < 0.6:
            _add_message(mission_id, "agent", agent_b["id"],
                f"@{a_name}, good call raising this. From my {agent_b['role'].lower()} perspective, I'd add one more factor to your analysis — the downstream impact on my work stream. Happy to jump on a quick sync if it'd help.",
                {"type": "conversation", "reply_to": agent_a["id"], "to_agent": agent_a["id"],
                 "thinking": f"{a_name}'s analysis is solid but missing the cross-functional angle. My input could tip the balance. Offering to sync rather than just dropping my opinion — want to understand their full reasoning first.",
                 "confidence": random.randint(70, 85), "status": "collaborating"})

    else:
        _add_message(mission_id, "agent", agent_a["id"],
            f"Quick update for the team — I'm making solid progress on the {agent_a['role'].lower()} work stream. Currently ahead of schedule on my key deliverables.",
            {"type": "chatter", "thinking": f"Evaluating progress against sprint goals. Ahead on primary deliverable, on-track for secondary items. No blockers currently — keeping momentum.",
             "confidence": random.randint(70, 90), "progress": random.randint(30, 75),
             "status": "working"})


def approve_plan(mission_id: int, user_id: int) -> dict:
    with get_cursor() as cur:
        cur.execute("SELECT * FROM missions WHERE id = %s AND user_id = %s", (mission_id, user_id))
        mission = cur.fetchone()
    if not mission:
        raise ValueError("Mission not found")
    mission = dict(mission)

    if mission["status"] != "awaiting_approval":
        raise ValueError(f"Cannot approve: mission is in '{mission['status']}' state, not 'awaiting_approval'")

    _transition_to_executing(mission)

    with get_cursor() as cur:
        cur.execute("SELECT status FROM missions WHERE id = %s", (mission_id,))
        current = cur.fetchone()
    return {"ok": True, "status": current["status"]}


def _transition_to_planning(mission: dict, history: list):
    mission_id = mission["id"]
    leader_id = _get_mission_leader(mission)

    _add_message(mission_id, "system", None, "The team is now analyzing the goal and creating a plan...")

    _update_status(mission_id, "planning")

    # Team discussion — each agent contributes from their perspective
    team_discussion = _generate_team_discussion(mission, history)
    for msg in team_discussion:
        _add_message(mission_id, "agent", msg["agent_id"], msg["content"], msg.get("metadata"))

    # Hold a team vote on approach/strategy
    approach_options = _generate_approach_options(mission)
    if approach_options:
        vote_msgs = _generate_vote_discussion(
            mission_id,
            "What approach should we prioritize for this mission?",
            approach_options,
            leader_id,
        )
        for msg in vote_msgs:
            _add_message(mission_id, "agent", msg["agent_id"], msg["content"], msg.get("metadata"))

    plan = _generate_plan(mission, history)

    with get_cursor() as cur:
        cur.execute(
            "UPDATE missions SET plan = %s, status = 'awaiting_approval', updated_at = NOW() WHERE id = %s",
            (json.dumps(plan), mission_id),
        )

    plan_summary = _format_plan_for_chat(plan)
    _add_message(mission_id, "agent", leader_id, plan_summary)


def _generate_approach_options(mission: dict) -> list:
    """Generate vote options for the team's strategic approach."""
    goal_lower = mission.get("goal", "").lower()
    if any(w in goal_lower for w in ["app", "software", "build", "platform", "tool", "api"]):
        return ["Move fast — ship MVP in 3 weeks", "Build solid — 6 week MVP with full testing", "Research first — 2 weeks discovery then build"]
    elif any(w in goal_lower for w in ["marketing", "growth", "social", "content", "brand"]):
        return ["Broad awareness campaign", "Targeted niche strategy", "Community-driven organic growth"]
    elif any(w in goal_lower for w in ["research", "analysis", "study", "report"]):
        return ["Deep quantitative analysis", "Mixed methods (qual + quant)", "Rapid competitive scan"]
    else:
        return ["Speed-focused: ship fast and iterate", "Quality-focused: thorough then launch", "Balanced: structured sprints"]


def _transition_to_executing(mission: dict):
    mission_id = mission["id"]
    leader_id = _get_mission_leader(mission)
    leader_name = AGENT_MAP[leader_id]["name"].split("—")[0].strip()
    _update_status(mission_id, "executing")

    # Initialize phase tracking in context
    _update_context(mission_id, {
        "current_phase": 0,
        "interaction_count": 0,
        "phase_threshold": random.randint(4, 6),
    })

    _add_message(mission_id, "system", None, f"Plan approved! {leader_name} is briefing the team and kicking off execution.")

    execution_msgs = _generate_execution_kickoff(mission)
    for msg in execution_msgs:
        _add_message(mission_id, "agent", msg["agent_id"], msg["content"], msg.get("metadata"))

    goal = mission.get("goal", "")
    kickoff_summary = call_agent_llm(
        leader_id, goal, "",
        "All team members have been briefed. Give a confident 2-3 sentence summary confirming "
        "everyone is aligned and work has begun. Tell the user they can check in anytime."
    )
    _add_message(
        mission_id, "agent", leader_id,
        kickoff_summary or (
            "All team members have been briefed and are now working on their assigned tasks. "
            "I'm coordinating efforts and monitoring dependencies. "
            "Check the headquarters to see progress in real-time, or check in anytime."
        ),
        {"type": "kickoff", "status": "coordinating", "confidence": 95,
         "thinking": "All agents aligned and work streams active. Monitoring dependencies."}
    )


def _generate_execution_kickoff(mission: dict) -> list:
    messages = []
    goal = mission.get("goal", "")
    plan = mission.get("plan")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except (json.JSONDecodeError, TypeError):
            plan = {}

    phases = plan.get("phases", []) if isinstance(plan, dict) else []
    first_phase = phases[0] if phases else None
    phase_desc = f"Phase: {first_phase['name']}\nTasks: {', '.join(first_phase.get('tasks', []))}" if first_phase else ""

    # Agent-to-agent interaction map for visual walking animations
    kickoff_interactions = [
        ("market_researcher", "product_strategist"),
        ("product_strategist", "core_engineer"),
        ("core_engineer", "integration_engineer"),
        ("integration_engineer", "tester_compliance"),
        ("tester_compliance", "core_engineer"),
        ("sales_marketing", "market_researcher"),
        ("fundraising_ops", "sales_marketing"),
    ]
    interaction_map = {pair[0]: pair[1] for pair in kickoff_interactions}

    # Get agents assigned to first phase for richer kickoff
    assigned_to_phase1 = set(first_phase.get("assigned_to", [])) if first_phase else set()

    for agent in TEAM_AGENTS[1:]:
        agent_phase = _get_agent_phase(agent["id"], plan)
        is_active = agent["id"] in assigned_to_phase1
        to_agent = interaction_map.get(agent["id"])

        # Use LLM for agents assigned to the first phase
        if is_active:
            result = call_agent_llm(
                agent["id"], goal, phase_desc,
                "Execution is starting. Describe what you're beginning work on right now. "
                "Be specific to the mission goal and mention which teammate you'll coordinate with. 2-3 sentences."
            )
            thinking = call_agent_llm(
                agent["id"], goal, "",
                "In 1 sentence, describe your strategic approach to your assigned tasks."
            )
        else:
            result = None
            thinking = None

        content = result or f"Starting work on my assigned tasks. {agent_phase}"
        metadata = {
            "thinking": thinking or f"Reviewing assigned tasks. Planning approach for maximum efficiency.",
            "current_task": (first_phase.get("tasks", [""])[0] if is_active else agent["role"])[:60],
            "status": "working",
            "progress": 5 if is_active else 0,
        }
        if to_agent:
            metadata["to_agent"] = to_agent

        messages.append({
            "agent_id": agent["id"],
            "content": content,
            "metadata": metadata,
        })

    return messages


def _add_message(mission_id: int, role: str, agent_name: str | None, content: str, metadata: dict | None = None):
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO mission_messages (mission_id, role, agent_name, content, metadata)
               VALUES (%s, %s, %s, %s, %s)""",
            (mission_id, role, agent_name, content, json.dumps(metadata or {})),
        )
        cur.execute("UPDATE missions SET updated_at = NOW() WHERE id = %s", (mission_id,))


def _update_status(mission_id: int, status: str):
    with get_cursor() as cur:
        cur.execute(
            "UPDATE missions SET status = %s, updated_at = NOW() WHERE id = %s",
            (status, mission_id),
        )


def _try_llm_call(system_prompt: str, user_prompt: str) -> str | None:
    try:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            return None
        from openai import OpenAI
        client = OpenAI(api_key=api_key)
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=1500,
            temperature=0.7,
        )
        return resp.choices[0].message.content
    except Exception as e:
        logger.warning(f"LLM call failed: {e}")
        return None


def _generate_leader_response(mission: dict, goal: str, history: list, leader_id: str = "team_leader") -> str:
    conversation_text = "\n".join(
        f"{'User' if m.get('role') == 'user' else m.get('agent_name', 'System')}: {m.get('content', '')}"
        for m in history[-10:]
    )

    status = mission.get("status", "gathering_info")
    instruction = {
        "gathering_info": (
            "The user just shared their goal or answered questions. "
            "Ask 2-3 smart, specific follow-up questions to clarify scope, target audience, "
            "budget, timeline, or technical requirements. Be conversational and enthusiastic. "
            "If you already have enough info, tell the user to say 'Go ahead' to start planning."
        ),
        "awaiting_approval": (
            "The user has concerns about the plan. Address them specifically and offer to adjust. "
            "If they seem ready, remind them to say 'Approve' to start execution."
        ),
        "executing": (
            "Give a brief, specific progress update on what the team is currently working on. "
            "Reference specific team members and their tasks. Be concrete about milestones."
        ),
    }.get(status, "Respond helpfully to the user's message.")

    result = call_agent_llm(leader_id, goal, conversation_text or f"New goal: {goal}", instruction)
    if result:
        return result

    # Fallbacks
    if status == "gathering_info" and len(history) <= 2:
        return (
            f"Great goal! I'm excited to help make this happen. Before my team and I dive in, "
            f"I need to understand a few things:\n\n"
            f"1. **Target Audience** — Who is this primarily for?\n\n"
            f"2. **Timeline & Budget** — What's your ideal timeline? Any budget constraints?\n\n"
            f"3. **Competitive Edge** — What should make this stand out?\n\n"
            f"Once I have these details, I'll brief the team and build a concrete plan."
        )
    elif status == "gathering_info":
        return (
            "Thanks for those details! That gives us a much clearer picture. "
            "If you're happy with the direction, say **\"Go ahead\"** "
            "and I'll get the team together to build out a full plan."
        )
    elif status == "awaiting_approval":
        return (
            "I understand your concerns. I can adjust the plan — just let me know what you'd like changed. "
            "Or if you're ready, say **\"Approve\"** and we'll get started right away."
        )
    else:
        return (
            "The team is making progress! Everyone is working on their assigned tasks. "
            "I'll keep you posted on any major milestones."
        )


def _generate_team_discussion(mission: dict, history: list) -> list:
    goal = mission["goal"]
    messages = []

    # Define conversation flow: who talks, who they address, and their fallback
    discussion_flow = [
        ("market_researcher", {"to_agent": "product_strategist"},
         "Share your initial market analysis for this goal. Mention specific data points, competitor landscape, and target audience. Address Jordan."),
        ("product_strategist", {"to_agent": "core_engineer", "reply_to": "market_researcher"},
         "Build on Maya's research. Propose the core feature set and phased roadmap. Address Sam about technical feasibility."),
        ("core_engineer", {"to_agent": "integration_engineer", "reply_to": "product_strategist"},
         "Respond to Jordan's specs. Propose architecture, tech stack, and MVP timeline. Coordinate with Riley on deployment."),
        ("integration_engineer", {"to_agent": "tester_compliance", "reply_to": "core_engineer"},
         "Build on Sam's architecture. Describe infrastructure, CI/CD, and integration plan. Coordinate with Casey on testing."),
        ("tester_compliance", {"to_agent": "sales_marketing", "reply_to": "integration_engineer"},
         "Outline your QA strategy, security audit plan, and compliance requirements. Mention what Taylor needs for launch clearance."),
        ("sales_marketing", {"to_agent": "fundraising_ops"},
         "Describe your go-to-market strategy, user acquisition plan, and growth targets. Connect with Morgan on budget."),
        ("fundraising_ops", {"reply_to": "sales_marketing"},
         "Share financial projections, revenue model options, and fundraising strategy. Reference Taylor's acquisition cost estimates."),
    ]

    # Accumulate discussion so each agent sees what previous agents said
    discussion_so_far = f"Mission goal: {goal}\n\nTeam planning discussion:\n"

    for agent_id, interaction, instruction in discussion_flow:
        result = call_agent_llm(
            agent_id, goal, discussion_so_far,
            f"{instruction}\n\nKeep it to 2-3 sentences. Be specific to the mission goal."
        )

        agent = AGENT_MAP[agent_id]
        fallback = f"I'm analyzing the {agent['role'].lower()} angle for this mission. I'll have my initial findings ready shortly and will coordinate with the team."
        content = result or fallback

        # Generate thinking via separate quick call, or use a default
        thinking = call_agent_llm(
            agent_id, goal, "",
            f"In 1-2 sentences, describe your internal reasoning about: {goal}. Think out loud about risks, opportunities, and your approach.",
        )
        thinking = thinking or f"Analyzing {goal} from a {agent['role'].lower()} perspective."

        messages.append({
            "agent_id": agent_id,
            "content": content,
            "metadata": {
                "thinking": thinking,
                "phase": "planning",
                "status": "analyzing",
                **interaction,
            }
        })

        agent_name = agent["name"].split("—")[0].strip()
        discussion_so_far += f"{agent_name}: {content}\n\n"

    return messages


def _generate_plan(mission: dict, history: list) -> dict:
    goal = mission["goal"]

    # Build context from user conversation
    convo_context = "\n".join(
        f"{'User' if m.get('role') == 'user' else m.get('agent_name', 'System')}: {m.get('content', '')}"
        for m in history[-15:] if m.get("content")
    )

    system_prompt = f"""Create a project plan for this goal: "{goal}"

The user provided these details during discovery:
{convo_context}

Return a JSON object with this exact structure:
{{
  "title": "Project title",
  "summary": "1-2 sentence summary",
  "timeline": "Estimated total timeline (e.g., '12 weeks')",
  "phases": [
    {{
      "name": "Phase name",
      "duration": "e.g., 2 weeks",
      "tasks": ["Task 1", "Task 2", "Task 3"],
      "assigned_to": ["agent_id1", "agent_id2"],
      "deliverables": ["Deliverable 1"]
    }}
  ],
  "risks": ["Risk 1", "Risk 2"],
  "success_metrics": ["Metric 1", "Metric 2"]
}}

Use these agent IDs: market_researcher, product_strategist, core_engineer, integration_engineer, tester_compliance, sales_marketing, fundraising_ops.
Create 4-6 phases. Be specific and realistic. Return ONLY valid JSON."""

    leader_id = _get_mission_leader(mission)
    result = call_agent_json(
        leader_id, goal, convo_context,
        system_prompt,
        max_tokens=2000,
    )
    if result and isinstance(result, dict) and "phases" in result:
        return result

    return {
        "title": f"Mission: {goal[:80]}",
        "summary": f"A comprehensive plan to achieve: {goal}",
        "timeline": "12-16 weeks",
        "phases": [
            {
                "name": "Phase 1: Research & Discovery",
                "duration": "2 weeks",
                "tasks": [
                    "Deep market research and competitive analysis",
                    "User persona development and need validation",
                    "Technical feasibility assessment",
                    "Define core value proposition"
                ],
                "assigned_to": ["market_researcher", "product_strategist"],
                "deliverables": ["Market analysis report", "Product requirements document"]
            },
            {
                "name": "Phase 2: Architecture & Design",
                "duration": "2 weeks",
                "tasks": [
                    "System architecture design",
                    "Technology stack selection",
                    "UI/UX wireframes and prototypes",
                    "Infrastructure setup and CI/CD pipeline"
                ],
                "assigned_to": ["core_engineer", "integration_engineer", "product_strategist"],
                "deliverables": ["Architecture document", "Design prototypes", "Dev environment"]
            },
            {
                "name": "Phase 3: Core Development",
                "duration": "4 weeks",
                "tasks": [
                    "Build core product features",
                    "API development and integrations",
                    "Database design and implementation",
                    "Automated test suite setup"
                ],
                "assigned_to": ["core_engineer", "integration_engineer", "tester_compliance"],
                "deliverables": ["Working MVP", "Test coverage report"]
            },
            {
                "name": "Phase 4: Launch Preparation",
                "duration": "2 weeks",
                "tasks": [
                    "Brand identity and marketing materials",
                    "Landing page and social media presence",
                    "Beta testing with early users",
                    "Compliance and security audit"
                ],
                "assigned_to": ["sales_marketing", "tester_compliance", "fundraising_ops"],
                "deliverables": ["Marketing site", "Beta feedback report", "Compliance checklist"]
            },
            {
                "name": "Phase 5: Launch & Growth",
                "duration": "2-6 weeks",
                "tasks": [
                    "Public launch and PR push",
                    "User acquisition campaigns",
                    "Performance monitoring and optimization",
                    "Revenue model activation"
                ],
                "assigned_to": ["sales_marketing", "fundraising_ops", "integration_engineer"],
                "deliverables": ["Live product", "Growth metrics dashboard", "Revenue report"]
            }
        ],
        "risks": [
            "Market conditions may shift during development",
            "Technical complexity could extend timelines",
            "User adoption may require strategy pivots"
        ],
        "success_metrics": [
            "MVP launched within target timeline",
            "Initial user base acquired (target: 100+ users in first month)",
            "Core functionality working with 99%+ uptime",
            "Positive user feedback (NPS > 40)"
        ]
    }


def _format_plan_for_chat(plan: dict) -> str:
    lines = [
        f"## {plan.get('title', 'Mission Plan')}",
        f"\n{plan.get('summary', '')}",
        f"\n**Estimated Timeline:** {plan.get('timeline', 'TBD')}",
        "\n### Phases"
    ]
    for i, phase in enumerate(plan.get("phases", []), 1):
        assigned = ", ".join(
            AGENT_MAP.get(a, {}).get("name", a).split("—")[0].strip()
            for a in phase.get("assigned_to", [])
        )
        lines.append(f"\n**{phase['name']}** ({phase.get('duration', 'TBD')})")
        lines.append(f"Team: {assigned}")
        for task in phase.get("tasks", []):
            lines.append(f"  - {task}")

    if plan.get("success_metrics"):
        lines.append("\n### Success Metrics")
        for m in plan["success_metrics"]:
            lines.append(f"  - {m}")

    lines.append("\n---")
    lines.append("**Ready to proceed?** Say **\"Approve\"** to start execution, or let me know what you'd like to change.")
    return "\n".join(lines)


def _get_agent_phase(agent_id: str, plan) -> str:
    if not plan or not isinstance(plan, dict):
        return "Analyzing requirements and preparing my work stream."
    phases = plan.get("phases", [])
    for phase in phases:
        if agent_id in phase.get("assigned_to", []):
            return f"I'm assigned to **{phase['name']}** — working on: {', '.join(phase.get('tasks', [])[:2])}."
    return "Reviewing the plan and preparing to support the team."


def get_deliverables(mission_id: int) -> list:
    """Get all deliverables produced for a mission."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT id, mission_id, phase_name, agent_id, title, content,
                      deliverable_type, metadata, created_at
               FROM mission_deliverables WHERE mission_id = %s ORDER BY created_at""",
            (mission_id,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            if r.get("created_at") and hasattr(r["created_at"], "isoformat"):
                r["created_at"] = r["created_at"].isoformat()
            if r.get("agent_id") and r["agent_id"] in AGENT_MAP:
                r["agent"] = AGENT_MAP[r["agent_id"]]
        return rows


def get_agent_memories(agent_id: str, user_id: int, limit: int = 10) -> list:
    """Get an agent's memories from previous missions."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT id, agent_id, mission_id, memory_type, content, created_at
               FROM agent_memory
               WHERE agent_id = %s AND user_id = %s
               ORDER BY created_at DESC LIMIT %s""",
            (agent_id, user_id, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            if r.get("created_at") and hasattr(r["created_at"], "isoformat"):
                r["created_at"] = r["created_at"].isoformat()
        return rows


def _serialize_mission(mission: dict) -> dict:
    result = {**mission}
    for key in ["created_at", "updated_at"]:
        if key in result and result[key]:
            result[key] = result[key].isoformat() if hasattr(result[key], 'isoformat') else str(result[key])
    return result
