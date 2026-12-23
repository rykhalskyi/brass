## Some ideas how to improve the bug-fix-local workflow on small language models

The challenge: small language models SLM are incapable for big edition and reads. Some technic must be invented to use them for bugfix.

*All tests are performed on the Brass orchestrator. ~/Source/brass/*

1. Use script nodes (introduced in 0.5.0) for deterministic git nodes
2. the planner is weak. what if to use multiple planner passes, each in own context.
  - make list of files
  - iterate file from file
  - deterministic split file to digestible pieces by methods. it can be flacky if there many connections between methods.
  - iterate from method to method. check and make fix plans.
  - second run through methods to brief summarize them and prepare to high level review
  - High level architecture review.


The idea is to use some hierarchical runs to make possible SLM to check and review multiple big files.

_____________________________________________________________

Yes. Your approach makes sense, and I think you're heading in the right direction. However, I would make one important architectural change:

**Don't try to make a 3B model behave like a senior developer with a large context window. Design a workflow in which a 3B model never needs to behave like one.**

Instead of asking the model to understand the entire repository, make it perform small, verifiable engineering tasks. Use deterministic tools for repository analysis, navigation, editing validation, and testing. Use the LLM for the parts that actually require semantic reasoning.

This is particularly important for Qwen2.5-Coder-3B and Llama 3.2-3B. They can be useful for localized code reasoning, but they are unreliable when asked to maintain a large mental model of a codebase.

I would build your bug-fix flow around five principles:

1. **Hierarchical decomposition** — reduce the scope of each reasoning task.
2. **Evidence-driven reasoning** — every conclusion must reference actual code.
3. **Deterministic orchestration** — scripts, not LLMs, control the workflow.
4. **Constrained editing** — models propose small patches, not entire files.
5. **Executable verification** — tests and static analysis determine whether a fix is valid.

Let's look at how I'd evolve your proposal.

# **1. Your hierarchical approach is correct, but I'd change the decomposition**

Your proposed sequence:

- List files.
- Iterate through files.
- Split files into methods.
- Analyze methods.
- Summarize methods.
- Perform architectural review.

This is a good starting point. But there is one potential problem: **splitting files into methods can destroy important semantic context.**

For example:

```
class UserService:    def __init__(self, repository):        self.repository = repository    def create_user(self, data):        validated = self.validate(data)        return self.repository.save(validated)    def validate(self, data):        ...
```

If you send `create_user()` independently, the model might not understand:

- Where `self.repository` comes from.
- What `validate()` guarantees.
- Whether `save()` has side effects.
- What invariants the class maintains.

I would use a hierarchy with progressively expanding context.

## **2. Use a hierarchy of context, not just a hierarchy of files**

I'd introduce four levels.

Level 1

**Repository context**

Deterministic analysis:

- Project structure
- Languages and frameworks
- Entry points
- Dependencies
- Test commands
- Git status and recent changes
- Symbol index

Level 2

**File context**

Analyze one file at a time:

- Purpose of the file
- Imports and dependencies
- Classes and functions
- Public interfaces
- Relationships with other files
- Relevant tests

Level 3

**Symbol context**

Analyze individual functions/classes:

- Implementation
- Callers
- Callees
- Input/output contracts
- Relevant state
- Potential failure conditions

Level 4

**Fix context**

The actual bug-fixing task:

- Bug description
- Reproduction
- Relevant symbols
- Relevant contracts
- Expected behavior
- Exact permitted edit scope

The important detail is that each level produces a structured artifact that the next level consumes.

For example, don't ask a model to summarize an entire file and then trust that summary forever.

Instead, create a file manifest using deterministic parsing, and let the model enrich it with semantic information.

### **Use AST parsing instead of arbitrary text splitting**

I'd strongly recommend Tree-sitter or language-specific AST parsers.

For each symbol, store something like:

```
{
  "symbol": "UserService.create_user",
  "file": "src/services/user.py",
  "start_line": 12,
  "end_line": 14,
  "type": "method",
  "calls": [
    "UserService.validate",
    "UserRepository.save"
  ],
  "called_by": [
    "UserController.register"
  ],
  "imports": [
    "UserRepository"
  ]
}
```

The symbol graph is especially valuable.

It lets your orchestrator retrieve related context without asking the model to discover everything itself.

For languages without a suitable parser, use simpler deterministic extraction and treat its results as lower-confidence metadata.

# **3. Introduce a dedicated fault-localization phase**

This is something missing from your original proposal.

Before planning a fix, the system should identify *where the bug probably is*.

I would not let the planner immediately start exploring the entire repository.

Instead, use several independent sources of evidence:

| Evidence                  | Deterministic technique |
| ------------------------- | ----------------------- |
| Error messages            | Stack trace parsing     |
| Failing tests             | Test runner output      |
| Recent modifications      | Git diff                |
| Suspicious code           | Static analysis         |
| Related functionality     | Symbol/call graph       |
| User description          | LLM extraction          |
| Existing regression tests | Test discovery          |

Then create a ranked list of candidate locations.

Example:

```
{
  "candidates": [
    {
      "file": "src/services/user.py",
      "symbol": "UserService.validate",
      "score": 0.92,
      "evidence": [
        "Stack trace references line 42",
        "Failing test exercises this method"
      ]
    },
    {
      "file": "src/repositories/user.py",
      "symbol": "UserRepository.save",
      "score": 0.61,
      "evidence": [
        "Called by the failing method"
      ]
    }
  ]
}
```

The scores can initially be rule-based. You don't need an LLM to calculate them.

The model can then investigate the top candidates.

**Important:** A ranking score is not a probability that the file contains the bug. It is a search-priority heuristic.

This can dramatically reduce the amount of code a small model needs to inspect.

# **4. Multiple planner passes: yes, but make them independent and specialized**

Your idea of multiple planning passes is probably one of the most promising parts.

However, I wouldn't simply run the same planner several times.

Different passes should have different responsibilities and output contracts.

I'd use something like this:

**Pass A — Repository reconnaissance**

Input: repository metadata, issue description

Output:

- Relevant files
- Candidate symbols
- Dependencies
- Potential test locations

**Pass B — Local investigation**

Input: one candidate symbol and its context

Output:

- What the code does
- Preconditions
- Postconditions
- Potential failure conditions
- Evidence with line references

**Pass C — Cross-symbol investigation**

Input: summaries of relevant symbols and dependency graph

Output:

- Interaction problems
- Incorrect assumptions between components
- Possible root cause

**Pass D — Fix planning**

Input: verified evidence from previous passes

Output:

- Root cause hypothesis
- Proposed modification
- Expected behavior
- Regression test
- Potential side effects

**Pass E — Plan review**

Input: proposed plan and original evidence

Output:

- Unsupported assumptions
- Missing dependencies
- Contradictions
- Whether the fix is sufficiently scoped

One particularly important rule:

**Don't pass only summaries between stages. Pass summaries together with references to the original source.**

For example:

```
{
  "claim": "validate() accepts empty usernames",
  "evidence": {
    "file": "src/services/user.py",
    "start_line": 42,
    "end_line": 47,
    "excerpt": "..."
  },
  "confidence": "high"
}
```

A later stage can retrieve the original code and independently verify the claim.

This helps prevent hallucinations from propagating through multiple planner stages.

# **5. Add a hypothesis-driven debugging loop**

I think this is potentially even more important than hierarchical planning.

Small models often make a mistake because they jump directly from a symptom to a solution.

Instead, force them to construct and test hypotheses.

For example:

```
Problem:
Creating a user with an empty username succeeds.

Hypothesis 1:
The validation method does not reject empty strings.

Evidence:
UserService.validate(), lines 42-47.

Hypothesis 2:
The controller bypasses validation.

Evidence:
UserController.register(), lines 18-25.

Hypothesis 3:
The repository transforms empty strings.

Evidence:
UserRepository.save(), lines 30-45.
```

Now let the orchestrator gather the necessary code and test each hypothesis.

The key is that a hypothesis must have:

- Supporting evidence.
- Contradicting evidence.
- A verification method.
- A status: unverified, supported, rejected.

The model must not be allowed to silently promote a hypothesis into a fact.

I would make this a first-class concept in Brass rather than just another prompt instruction.

## **A useful additional technique: ask for counterexamples**

After a model proposes a fix, ask a separate investigation pass:

> Assume this proposed fix is wrong. Find a concrete execution path where the bug still exists, or where the fix introduces a regression.

This is a useful adversarial review technique.

However, don't confuse a model's inability to find a counterexample with proof that the fix is correct. Tests and deterministic checks remain authoritative.

# **6. Constrain the editing process aggressively**

This is where I'd be particularly strict with 3B models.

Never ask them to rewrite a complete file unless absolutely necessary.

Instead, give them a narrowly defined editing contract.

For example:

```
{
  "operation": "replace_symbol",
  "file": "src/services/user.py",
  "symbol": "UserService.validate",
  "expected_original_hash": "abc123",
  "reason": "Reject empty usernames",
  "constraints": [
    "Do not modify other methods",
    "Preserve the existing signature",
    "Preserve existing exception types"
  ]
}
```

The model returns a patch, not a rewritten file.

Your orchestrator then:

1. Checks that the target file hasn't changed.
2. Checks that the expected symbol exists.
3. Applies the patch.
4. Verifies that changes are within the permitted scope.
5. Runs syntax checks.
6. Runs targeted tests.

If any check fails, reject the patch.

This prevents a surprisingly common failure mode: a small model produces a plausible-looking implementation while accidentally deleting unrelated code.

### **Consider a two-step editing protocol**

**Step 1: Generate a patch plan.**

```
{
  "target": "UserService.validate",
  "change_type": "add_condition",
  "condition": "username must not be empty",
  "expected_effect": "empty username raises ValueError"
}
```

**Step 2: Generate the actual diff.**

This separates semantic reasoning from code generation.

You can even use different models for the two operations.

# **7. Let deterministic tools do most of the repository work**

Your introduction of script nodes in Brass 0.5.0 is a very good foundation.

I'd expand their responsibilities significantly.

| Operation                | Recommended implementation |
| ------------------------ | -------------------------- |
| Git status               | Script                     |
| Git diff                 | Script                     |
| File discovery           | Script                     |
| Symbol extraction        | AST / Tree-sitter          |
| Call graph               | Static analysis            |
| Find references          | Language server / grep     |
| File chunking            | Deterministic              |
| Test discovery           | Test framework             |
| Test execution           | Script                     |
| Syntax validation        | Compiler/parser            |
| Patch application        | Script                     |
| Patch scope validation   | Script                     |
| Root cause investigation | LLM                        |
| Fix planning             | LLM                        |
| Patch generation         | LLM                        |
| Code review              | LLM + static checks        |

One architectural rule I'd establish:

**The LLM should never be responsible for determining whether a deterministic operation succeeded.**

For example, don't ask:

> Did you successfully fix the bug?

Instead, the orchestrator knows whether:

- The patch applied.
- The file parses.
- The test passed.
- The diff is within scope.

The LLM can interpret the results, but it doesn't decide what happened.

# **8. An idea I'd strongly consider: context capsules**

I would introduce a concept called a *Context Capsule*.

A capsule is a small, self-contained package of information for one reasoning task.

For example, when investigating `UserService.validate`, Brass creates:

```
Context Capsule: UserService.validate

1. Original problem
   Creating a user with an empty username succeeds.

2. Target symbol
   UserService.validate()

3. Source code
   Exact implementation, including line numbers.

4. Class context
   Class declaration, constructor, fields.

5. Dependencies
   UserRepository.save()

6. Callers
   UserController.register()

7. Tests
   test_create_user_empty_username()

8. Contracts
   Expected: empty username raises ValueError.

9. Constraints
   Do not modify public interfaces.
```

The capsule should have a strict token budget.

If the information doesn't fit, don't blindly truncate it. Prioritize:

1. Target source.
2. Direct dependencies.
3. Relevant callers.
4. Tests.
5. Broader architectural context.

This makes the model's task much more predictable.

It also makes debugging Brass itself easier because you can inspect exactly what context was delivered to each agent.

# **9. An alternative worth exploring: test-driven bug fixing**

I would seriously consider making this the default workflow.

Instead of asking the model to fix a bug based on a description, ask it to produce a regression test first.

## **Test-driven bug-fix workflow**

1. **Understand the bug**

   Extract expected and actual behavior.

2. **Locate relevant code**

   Use stack traces, symbol graphs and static analysis.

3. **Create a regression test**

   Ask the model to write a test demonstrating the bug.

4. **Run the test**

   Required

   &#x20;Confirm that it fails for the expected reason.

5. **Generate a minimal patch**

   Restrict the model to the relevant symbols.

6. **Run regression test**

   Required

   &#x20;The test must now pass.

7. **Run existing tests**

   Check for regressions.

8. **Inspect the final diff**

   Validate scope and unintended modifications.

This changes the problem significantly.

The model no longer needs to understand the entire project and determine whether its solution is correct.

It needs to solve a much smaller problem:

> Make this specific failing test pass without breaking existing tests.

Of course, a model can also write a bad regression test. That's why you should check that the test actually reproduces the reported problem and that it fails for the intended reason.

# **10. Another interesting technique: use multiple small models as specialized agents**

You mentioned using multiple planner passes. You could take this further.

I wouldn't necessarily use multiple agents to independently solve the entire problem. That is expensive and can amplify hallucinations.

Instead, specialize them:

| Agent                | Responsibility                          |
| -------------------- | --------------------------------------- |
| Investigator         | Identify relevant code                  |
| Explainer            | Explain local implementation            |
| Hypothesis generator | Propose possible root causes            |
| Fix planner          | Create minimal modification plan        |
| Patch generator      | Generate code diff                      |
| Adversarial reviewer | Look for mistakes in the proposed patch |

These don't need to be different models.

You can use the same Qwen model with different prompts and isolated contexts.

One important detail: don't let the reviewer simply inherit all the patch generator's reasoning. Give it the original bug report, relevant source code, proposed patch, and tests. Otherwise, it may inherit the same mistaken assumptions.

# **11. Proposed Brass architecture**

Putting everything together, this is the workflow I'd experiment with.

**BUG REPORT**

User description / issue / exception

**1. REPOSITORY SCAN**

Script nodes

Git, AST, files, tests, dependencies, symbols

**2. FAULT LOCALIZATION**

LLM + scripts

Candidate files, symbols, ranked hypotheses

**3. CONTEXT CAPSULE BUILDER**

Script nodes

Gather source, callers, callees, tests, contracts

**4. INVESTIGATION**

Multiple isolated LLM passes

Symbol analysis, cross-symbol analysis, hypothesis testing

**5. FIX PLAN**

LLM

Root cause, target symbols, regression test, minimal change

**6. TEST GENERATION**

LLM + scripts

Generate and execute regression test

**7. PATCH GENERATION**

LLM

Minimal patch within permitted scope

**8. VALIDATION**

Deterministic

Patch checks, syntax, regression tests, full tests

**SUCCESS / REJECT / RETRY**

No unverified patch is accepted

## **A useful addition: bounded retries**

Don't just retry the same prompt when a step fails.

Use failure-specific recovery:

| Failure                             | Recovery                                         |
| ----------------------------------- | ------------------------------------------------ |
| Model references nonexistent symbol | Rebuild capsule with symbol index                |
| Patch doesn't apply                 | Refresh source and regenerate patch              |
| Syntax error                        | Return parser diagnostics                        |
| Regression test fails               | Return failure output and relevant source        |
| Existing test breaks                | Expand context to affected caller                |
| No root cause identified            | Investigate next candidate location              |
| Repeated failure                    | Stop and request larger model/human intervention |

This is important because unlimited retries with the same small model can make the situation worse.

# **12. What I would implement first**

I would resist implementing the entire architecture immediately. You need experimental evidence about which techniques actually improve your models.

I'd prioritize these features:

Highest priority

**1. Context Capsule Builder**

This is probably the highest-value investment. It improves every subsequent LLM operation without requiring a stronger model.

**2. Symbol Index and Dependency Graph**

Use AST/Tree-sitter to provide accurate code navigation. Avoid asking a 3B model to discover relationships that a parser can extract.

**3. Evidence-Based Planner**

Require every important claim to reference actual source code. Introduce hypotheses with explicit verification status.

**4. Regression-Test-First Workflow**

Force the workflow to establish a reproducible failure before attempting a fix.

**5. Constrained Patch Generation**

Generate small diffs and validate their scope deterministically.

**6. Specialized Planner Passes**

Only after the above works, introduce the multi-pass investigation and architectural review.

## **13. How to measure whether this actually works**

I'd create a benchmark specifically for Brass.

Use perhaps 30–50 real bug-fix tasks from relatively small repositories.

Run each task with:

| Experiment | Workflow                                                    |
| ---------- | ----------------------------------------------------------- |
| A          | Current single-agent workflow                               |
| B          | Multiple planner passes                                     |
| C          | Hierarchical context                                        |
| D          | Context capsules + hierarchical context                     |
| E          | Full workflow with regression tests and constrained patches |

Measure:

- Correct root cause identification.
- Regression test correctness.
- Percentage of patches that apply.
- Percentage of fixes passing tests.
- Percentage of fixes introducing regressions.
- Hallucinated file/symbol references.
- Token consumption.
- Number of LLM calls.
- Total execution time.

Most importantly, measure **verified fix rate**, not the model's claimed success rate.

A workflow that solves 30% of tasks reliably is more useful than one that claims to solve 80% but produces fabricated implementations.

# **14. One more idea: introduce a capability escalation mechanism**

I wouldn't force every task through the same SLM workflow.

Classify tasks by complexity:

| Complexity                         | Strategy                           |
| ---------------------------------- | ---------------------------------- |
| Localized condition/validation bug | SLM directly                       |
| Single-function logic bug          | SLM + context capsule              |
| Multiple related functions         | Hierarchical investigation         |
| Cross-module bug                   | Multiple investigation passes      |
| Architectural bug                  | Larger model or human intervention |

This is especially useful in a multi-provider orchestrator.

The orchestrator should recognize when the local model is out of its depth rather than endlessly trying to compensate with more prompts.

# **My overall recommendation**

I think your original idea is sound, but I would shift its center of gravity.

Your initial proposal focuses on:

*How can I split a large codebase into smaller pieces so that a weak model can understand it?*

I'd reframe the problem as:

*How can I construct a small, verifiable engineering task from a large codebase, so that a weak model can solve it reliably?*

These are subtly different approaches.

The first one tries to improve the model's understanding.

The second one reduces how much understanding the model needs.

**For Brass, I'd build three foundational abstractions:**

1. `SymbolGraph` — deterministic knowledge of the repository.
2. `ContextCapsule` — a bounded, evidence-backed context for an individual task.
3. `FixPlan` — a structured, verifiable contract describing the intended modification.

Everything else can be composed around these abstractions using your existing flow and script nodes.

I particularly like the potential of `ContextCapsule`: it could become a reusable building block not only for bug fixing, but also code explanation, refactoring, code review, and test generation.

One final thought: don't underestimate the value of deterministic orchestration. With small models, the quality of the information they receive and the restrictions placed on their actions can matter more than the sophistication of the prompt itself.
