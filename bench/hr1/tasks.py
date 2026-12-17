"""HR1 task definitions and deterministic Precision / Recall / F1 graders."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Hr1Score:
    task_id: str
    category: str
    precision: float
    recall: float
    f1: float
    exact_match: bool
    gold: tuple[str, ...]
    predicted: tuple[str, ...]


def score_set(task_id: str, category: str, gold: set[str], predicted: set[str]) -> Hr1Score:
    """Compute exact precision, recall, and F1 between ``gold`` and ``predicted`` string sets."""
    g = {s.strip() for s in gold if s.strip()}
    p = {s.strip() for s in predicted if s.strip()}
    if not g and not p:
        return Hr1Score(task_id, category, 1.0, 1.0, 1.0, True, (), ())
    tp = len(g & p)
    prec = tp / len(p) if p else 0.0
    rec = tp / len(g) if g else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return Hr1Score(
        task_id=task_id,
        category=category,
        precision=round(prec, 4),
        recall=round(rec, 4),
        f1=round(f1, 4),
        exact_match=(g == p),
        gold=tuple(sorted(g)),
        predicted=tuple(sorted(p)),
    )


HR1_TASK_CATALOG = [
    # Category 1: Exact Java semantic impact (overloads, hierarchy, var/generics, decoys)
    {
        "id": "hr1-sem-01-overload-callers",
        "category": "exact-semantics",
        "question": "List every exact caller method invoking Pricer.price(String) (1-arg overload only, excluding StockQuote.price and the 2-arg overload).",
        "gold": {
            "com.bench.app.Checkout.single(Pricer)",
            "com.bench.app.VarUser.compute()",
        },
    },
    {
        "id": "hr1-sem-02-transitive-implementers",
        "category": "exact-semantics",
        "question": "List every class implementing or extending com.bench.model.Pricer (directly or indirectly).",
        "gold": {
            "com.bench.model.BasePricer",
            "com.bench.impl.RetailPricer",
            "com.bench.impl.BulkPricer",
        },
    },
    {
        "id": "hr1-sem-03-var-bytecode-dependents",
        "category": "exact-semantics",
        "question": "List every Java file whose compiled bytecode references com.bench.model.Pricer (including var-inferred references without an import).",
        "gold": {
            "src/main/java/com/bench/model/BasePricer.java",
            "src/main/java/com/bench/impl/BulkPricer.java",
            "src/main/java/com/bench/app/Checkout.java",
            "src/main/java/com/bench/app/Factory.java",
            "src/main/java/com/bench/app/VarUser.java",
        },
    },
    {
        "id": "hr1-sem-04-impact-signature-break",
        "category": "exact-semantics",
        "question": "For the working-tree edit to Pricer.java, report changed public signature names and affected tests.",
        "gold": {
            "sig:Pricer.price",
            "test:src/test/java/com/bench/app/CheckoutTest.java",
        },
    },
    # Category 2: Cross-repository blast radius & version skew
    {
        "id": "hr1-xrepo-01-downstream-files",
        "category": "cross-repo",
        "question": "List every downstream file in linked sibling repositories that depends on core-lib's Token.java.",
        "gold": {
            "service-a:src/main/java/com/bench/svc/AuthService.java",
            "app-b:src/main/java/com/bench/app/Gateway.java",
        },
    },
    {
        "id": "hr1-xrepo-02-version-skew",
        "category": "cross-repo",
        "question": "Identify any cross-repo version skew edges where a downstream repo declares an older core-lib version.",
        "gold": {
            "service-a->core-lib:1.0.0!=1.1.0",
        },
    },
    {
        "id": "hr1-xrepo-03-imported-metadata",
        "category": "cross-repo",
        "question": "Without a live link to service-a, detect downstream usage of Token.java from imported metadata.",
        "gold": {
            "svc-import:src/main/java/com/bench/svc/AuthService.java",
        },
    },
    {
        "id": "hr1-xrepo-04-impact-xrepo-combined",
        "category": "cross-repo",
        "question": "In one dx impact call on core-lib, capture the changed signature, downstream repos, and version skew.",
        "gold": {
            "sig:Token.value",
            "dep:service-a:src/main/java/com/bench/svc/AuthService.java",
            "dep:app-b:src/main/java/com/bench/app/Gateway.java",
            "skew:service-a->core-lib",
        },
    },
    # Category 3: Hidden evolutionary coupling, risk review & cross-language SCIP
    {
        "id": "hr1-evo-01-working-tree-hidden-coupling",
        "category": "evolution-and-scip",
        "question": "For the working-tree edit to pkg/billing.py, catch every strongly coupled (>=60%) file missing from the diff.",
        "gold": {
            "config/tax_rules.yaml",
        },
    },
    {
        "id": "hr1-evo-02-branch-review-coupling",
        "category": "evolution-and-scip",
        "question": "For the branch commit HEAD~1..HEAD on pkg/billing.py, catch missing strongly coupled files and changed signature.",
        "gold": {
            "coupling:config/tax_rules.yaml",
            "sig:charge",
        },
    },
    {
        "id": "hr1-evo-03-hotspot-knowledge-loss",
        "category": "evolution-and-scip",
        "question": "Identify risk level and inactive-owner knowledge loss on pkg/billing.py in dx insights review.",
        "gold": {
            "risk:high",
            "knowledge_loss:pkg/billing.py",
        },
    },
    {
        "id": "hr1-evo-04-scip-ts-exact",
        "category": "evolution-and-scip",
        "question": "Using index.scip on the TypeScript module, find exact callers of Codec.encode and implementers of Codec.",
        "gold": {
            "caller:web.client.send()",
            "impl:web.codec.JsonCodec",
        },
    },
]
