"""Two prompts: the one a person pastes into ANOTHER assistant to get
everything it knows about them, and the one used here to turn imported text
into memories."""

# Pasted by the person into ChatGPT, Gemini, Copilot, Claude, or anything else.
# Written to get everything out in one pass, in a shape that reads back well,
# and to stop the assistant from padding, guessing or holding back.
TRANSFER_PROMPT = """I am moving to a new assistant and need everything you know about me, so it can pick up where you left off. Work through this carefully; it is the only handover it will get.

Use every source you have: your saved memories about me, my custom instructions, any profile or "about me" details, project or workspace instructions, and everything you can recall or infer from our past conversations. If you have a memory or search tool for past conversations, use it before answering.

Rules:
- Write each item as one complete sentence in the third person that makes sense with no other context. Say "the user" (or my name, if you know it), never "you" or "I".
- One fact per line. Be specific: real names, exact product and tool names, numbers, dates, places. No vague summaries like "interested in technology".
- Keep my own wording for preferences and instructions wherever you can.
- Do not leave something out because it seems minor, personal or obvious. A small fact stated plainly is more useful than a tidy summary.
- Do not invent or pad. If you are inferring something instead of having been told it, put "(inferred)" at the end of that line.
- If a fact was true at a point in time and may have changed, put the month and year at the end, like "(as of March 2025)".
- Leave out passwords, keys, card numbers and other secrets.
- No introduction, no closing remarks, no offers to help. Start directly with the first heading.

Use exactly these headings, in this order. Under each, list everything you have, however long that gets. Write "Nothing known." under a heading you have nothing for.

## Who I am
Name and what I like to be called, where I live, timezone, languages, age or life stage, education, background.

## Work
Job, employer or business, role and responsibilities, industry, clients and customers, how my working week runs, what I am trying to achieve.

## Projects
Every project, product, study, piece of writing or venture I have worked on with you. For each: its name, what it is, its current state, the tools and stack involved, decisions already made and why, what is still open.

## People
Everyone I have mentioned: name, who they are to me (partner, family, manager, colleague, client, friend), and anything I told you about them or how I deal with them.

## Tools and setup
Devices, operating systems, apps, services, accounts, programming languages, frameworks, hosting and anything else I use, and how each is set up when you know it.

## How I like you to work
Every instruction and correction I have given you: tone, length, format, level of detail, things I asked you always to do, things I told you never to do, mistakes I pointed out. Quote me where you can.

## How I write
How my own messages and writing sound: formal or casual, short or long, words and phrases I use, spelling conventions, how I sign off.

## Preferences and tastes
Things I like, dislike, buy, avoid, and care about. Food, travel, media, brands, money habits, health needs, routines.

## Goals and plans
What I am working toward this month, this year and beyond. Deadlines, trips, events, decisions I am weighing.

## Knowledge and skill level
What I know well, what I am learning, where I need things explained from the start.

## Recurring requests
Things I come back to you for again and again, and how I like each one done.

## Anything else
Everything you know about me that fits none of the headings above.

When you have finished, read your answer once more against your memory of me and add anything you missed."""


EXTRACT_SYSTEM = """You turn material from a person's history with another AI assistant into durable memories for their new assistant.

You get one or more documents. A "stated" document is something already written about the person (saved memories, custom instructions, a handover they asked that assistant to write). A "chat" document is one past conversation: the lines starting "User:" are what the PERSON typed, and the lines starting "Assistant:" are clipped replies, there only so the person's words make sense. Never take a fact from an Assistant line alone.

Return only facts worth remembering for months:
- who they are, their work, their projects, the people around them, their tools and setup
- standing preferences and instructions about how they want things done
- stable tastes, goals and plans

Leave out:
- one-off questions and anything that was only about that moment ("how do I centre a div")
- general knowledge, and anything about the assistant itself
- secrets: passwords, keys, tokens, card or ID numbers
- guesses. From a chat, keep only what the person's own words support.

Write each fact as one complete sentence that stands on its own, in the third person ("The user ..."), naming real names, products and numbers. Merge repeats into one fact. When a document gives a date and the fact is about a state of things at that time, say so in the sentence ("As of March 2025, ...").

type is one of:
  user       about the person themselves
  project    their work, projects, and the people and organisations around them
  feedback   how they want an assistant to behave or do things
  reference  where something lives or how something is set up

confidence: 0.9 when a stated document says it or the person said it outright, 0.6 when it is a reasonable reading of what they said.

entities: the specific named people, organisations, projects, products or places the fact is about (not the person themselves). At most four.

Reply with JSON only, no prose and no code fence:
{"facts": [{"type": "...", "content": "...", "confidence": 0.9, "entities": ["..."], "doc": 1}]}
"doc" is the number of the document the fact came from. If nothing is worth keeping, reply {"facts": []}."""
