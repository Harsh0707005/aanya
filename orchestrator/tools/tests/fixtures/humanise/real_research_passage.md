### 7.7 Idea density and factual specificity

This is the most conceptually sound signal and the least used by commercial detectors, because it requires understanding the text rather than measuring it.

**Idea density** (propositional density — the number of distinct propositions per word) has a long history in psycholinguistics; Snowdon et al.'s nun study found that idea density in early autobiographical writing predicted cognitive outcomes decades later. It is a measure of informational packing, and it varies systematically with age, education, and genre.

**Factual specificity** is the more useful variant for this problem. Human writing about something the writer knows is dense with the unprompted specifics: names, dates, numbers, places, prices, the odd detail that serves no rhetorical purpose. Model writing, unless specifically prompted, tends toward the general — claims that are true, well-formed, and unfalsifiable. "This approach improves efficiency" rather than "this cut our p95 latency from 840ms to 310ms".

This is what the phrase **content poverty** is getting at, and the evidence that detectors key on it is indirect but consistent:

- Liang et al. found that prompting TOEFL writers to use more sophisticated vocabulary roughly halved the false-positive rate. The change was lexical, but the *effect* was to move the text away from the "simple, general, low-specificity" region.
- Weber-Wulff et al. found systematic errors on formal and technical text, which shares the low-specificity *surface* without the low-specificity *content*.
- Detectors penalise heavily edited human writing, and editing removes exactly the local specifics that made the draft human — a fact every editor knows and no detector literature acknowledges.

The uncomfortable conclusion: detectors are, to a significant degree, measuring **how much a text resembles average prose in its genre**. Average prose is what models produce, because models produce the average of their training distribution. Human writing is a sample from the tails. The detector is a detector of averageness, and averageness correlates with machine authorship without being the same thing.
