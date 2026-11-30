"""Local, session-only guidance for finding a decision from an earlier run."""
from __future__ import annotations

import argparse
import ast
from functools import lru_cache
import json
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from briefcase.cli import _ux
from briefcase.cli._record_observation import SourceCheck as _SourceCheck

GROUP = "start"
ORDER = 25
_TABLE = Path(__file__).with_name("record_guidance_v1.json")


def register(sub) -> None:
    parser = sub.add_parser(
        "record-help",
        help="Find an existing decision using evidence from the original run.",
        description="Describe what you want to find and what you know about the original run. Pass a question "
                    "as an argument or pipe the question and any answer on separate lines. Input stays local.",
        epilog="To report a lookup in a terminal or pipe, put SOURCE RESULT READER SOURCE_MATCH TARGET_MATCH "
               "[COVERAGE] on one line. For a complete JSONL search with no match, enter jsonl no-match me "
               "original original complete. If the command displays a lookup summary to review, add a final "
               "line with summary key=value ... (using reader, source-match, target-match, count and optional "
               "coverage) or summary unresolved.",
    )

    def private_syntax_error(_message: str) -> None:
        parser.exit(2, "Invalid record-help arguments. See record-help --help.\n")

    parser.error = private_syntax_error
    parser.add_argument("question", nargs="?", help="Question and known facts about the original run.")
    parser.add_argument("--answer", action="append",
                        help="For menu questions, enter the displayed number or exact label. Otherwise, use free text.")
    parser.add_argument("--followup", "--exporter-answer", dest="exporter_answer", action="append", metavar="ANSWER",
                        help="Supply one follow-up answer about the original run or one detail "
                             "from a downstream lookup you performed.")
    parser.add_argument("--evidence-reply", action="append", help=argparse.SUPPRESS)
    parser.add_argument("--verify-jsonl", metavar="FILE", action="append",
                        help="Check a local JSONL file for the original decision ID. Enter the ID at the hidden prompt "
                             "or send it as one line on stdin.")
    parser.add_argument("--static", action="store_true", help="Print the complete offline guide.")
    parser.add_argument("--source", metavar="{jsonl,receiver,storage}", action="append",
                        help="Source inspected for the original decision ID or run-unique marker. Pair with --result.")
    parser.add_argument("--result", metavar="{matched,no-match,unverified}", action="append",
                        help="Observed result at that source. Use matched only for an unambiguous original match.")
    for flag, values, meaning in (
        ("reader", "me,another,unverified", "Who performed the lookup."),
        ("source-match", "original,different,unverified", "Whether you checked the source used by the original run."),
        ("target-match", "original,different,unverified",
         "Whether you looked up the original decision ID or unique marker."),
        ("coverage", "complete,partial,unverified",
         "How much of the source you searched. Report complete to establish no match."),
        ("summary-reader", "me,another,unsure",
         "Confirm or update who performed the lookup when reviewing a lookup summary."),
        ("summary-source-match", "original,different,unsure",
         "Confirm or update whether you checked the source used by the original run when reviewing a lookup summary."),
        ("summary-target-match", "exact_original,different,unsure",
         "Confirm or update which decision ID or unique marker was checked when reviewing a lookup summary."),
        ("summary-count", "one,zero,multiple,unsure",
         "Confirm or update how many matching records were found when reviewing a lookup summary."),
        ("summary-coverage", "complete,partial,unsure",
         "Confirm or update how much of the source was searched when reviewing a lookup summary."),
    ):
        parser.add_argument("--" + flag, metavar="{" + values + "}", action="append", help=meaning)
    parser.add_argument("--leave-unresolved", action="store_true",
                        help="Leave an unresolved lookup summary unconfirmed without making an original-record claim.")
    parser.set_defaults(func=cmd_record_help)


def _matches(rule: Dict[str, Any], evidence: str) -> bool:
    alternatives = rule.get("any", [])
    flags = 0 if rule.get("caseSensitive") else re.I
    return (all(re.search(pattern, evidence, flags) for pattern in rule.get("all", []))
            and (not alternatives or any(re.search(pattern, evidence, flags) for pattern in alternatives))
            and not any(re.search(pattern, evidence, flags) for pattern in rule.get("none", [])))


def _file_read_operand(table, before):
    """The filename occupies the read verb's object span and is not a stream or a label."""
    spec = table["lookupEvidence"]
    return any(re.fullmatch(spec["operandWords"], before[verb.end():], re.I)
               for verb in re.finditer(spec["fileVerb"], before, re.I))


def _declared_destination(table, clause):
    """Read the exporter's type independently of whether its filename or endpoint was supplied."""
    spec = table["destinationDeclaration"]
    declaration = re.match(spec["subject"] + spec["lead"], clause, re.I)
    possible = declaration is None
    if possible:
        declaration = (re.match(spec["subject"] + spec["possibleAfter"], clause, re.I)
                       or re.match(spec["possibleQuestion"].replace("{subject}", spec["subject"]), clause, re.I))
    if not declaration:
        return None
    value = clause[declaration.end():]
    if re.fullmatch(spec["fileQualifier"] + table["fileMentions"], value, re.I):
        kind = "file"
    else:
        kind = next((name for name, pattern in spec["values"].items() if re.fullmatch(pattern, value, re.I)), None)
    return "possible" if possible and kind else kind


def _source_text(table, text, path_aliases=None):
    """Opaque values can correlate observations. Their spelling cannot select a source."""
    spans = {(match.start(1), match.end(1)) for pattern in table["opaqueBindings"]
             for match in re.finditer(pattern, text, re.I)}
    file_spans = []
    declaration = table["destinationDeclaration"]
    file_declaration = declaration["subject"] + declaration["lead"] + declaration["fileQualifier"]
    # A literal --to value belongs to the launch wrapper. Child program arguments do not.
    wrapper_paths = set()
    wrapper_children = set()
    for wrapper in re.finditer(table["inlineNode"]["wrapperCommand"], text):
        wrapper_children.add(wrapper.span(3))
        for option in re.finditer(table["inlineNode"]["wrapperOption"], wrapper.group(2)):
            if option.group(1) == "--to" and option.group(2):
                start, end = option.span(2)
                wrapper_paths.add((wrapper.start(2) + start, wrapper.start(2) + end))
    for quoted in re.finditer(table["quoteSpans"], text):
        index = quoted.lastindex
        if quoted.span() in wrapper_children:
            component = re.search(r"[^/\\]+$", quoted.group(index))
            if component:
                spans.add((quoted.start(index), quoted.start(index) + max(0, component.start() - 1)))
            continue
        if quoted.span() in wrapper_paths and quoted.group(index).endswith(".jsonl"):
            file_spans.append(quoted.span(index))
            continue
        launch_literal = (re.search(table["launchLiteralContext"], text[:quoted.start()], re.I)
                          and re.fullmatch(table["launchLiteralValue"], quoted.group(index), re.I))
        clause_prefix = re.split(table["split"], text[:quoted.start()], flags=re.I)[-1].lstrip()
        if not launch_literal and not (
            (re.search(table["sourceLiteralContext"], text[:quoted.start()], re.I)
             or re.fullmatch(file_declaration, clause_prefix, re.I))
            and re.fullmatch(table["sourceLiteralValue"], quoted.group(index), re.I)
        ):
            spans.add(quoted.span(index))
        elif quoted.group(index).lower().endswith(".jsonl") and "://" not in quoted.group(index):
            file_spans.append(quoted.span(index))
    for name in table["opaqueRoles"]:
        for tier in table["entities"][name]["tiers"]:
            for template in tier["patterns"]:
                pattern = re.sub(r"\{\{(\w+)\}\}", lambda m: table["entityGrammar"][m.group(1)], template)
                for found in re.finditer(pattern, text, re.I):
                    if not any(re.search(reject, found.group(1), re.I) for reject in table["entities"][name]["reject"]):
                        spans.add(found.span(1))
    for path in re.finditer(table["fileMentions"], text, re.I):
        start, end = path.span()
        clauses = re.split(table["split"], text[:start], flags=re.I)
        clause = clauses[-1]
        continued = (len(clauses) > 1 and re.search(table["filePathContinuation"], clause, re.I)
                     and re.fullmatch(table["filePathAntecedent"], clauses[-2], re.I))
        if not ((start, end) in wrapper_paths or continued or _file_read_operand(table, clause)
                or re.fullmatch(file_declaration, clause.lstrip(), re.I)
                or re.search(table["fileRoleBefore"], clause, re.I)
                or re.search(table["fileRoleAfter"], text[end:], re.I)):
            spans.add((start, end))
    chars = list(text)
    for start, end in spans:
        chars[start:end] = "_" * (end - start)
    for start, end in file_spans:
        qualifier = re.match(r"[a-zA-Z][a-zA-Z0-9_.-]*:", text[start:end])
        if qualifier:
            start += qualifier.end()
        chars[start:end - 6] = "_" * (end - start - 6)
        if path_aliases is not None:
            path_aliases.setdefault("".join(chars[start:end]), set()).add(text[start:end])
    return "".join(chars)


def _positive_destinations(table, clauses):
    return {name for name, assertions in table["positiveDestinations"].items()
            if any(re.search(pattern, clause, re.I) for clause in clauses for pattern in assertions)}


def _stream_artifacts(spec, clause):
    """Bind each artifact to its stream operand, including when two streams are described together."""
    bindings = set()
    mentions = sorted((token.start(), token.end(), name) for name, pattern in spec["streams"].items()
                      for token in re.finditer(pattern, clause, re.I))
    for i, (start, end, stream) in enumerate(mentions):
        left = clause[mentions[i - 1][1] if i else 0:start]
        right = clause[end:mentions[i + 1][0] if i + 1 < len(mentions) else len(clause)]
        forward = re.match(spec["forward"], right, re.I)
        backward = re.search(spec["backward"], left, re.I)
        operands = []
        if forward:
            operands.append(re.split(spec["cut"], forward.group(1), maxsplit=1, flags=re.I)[0])
        if backward:
            operands.append(re.split(spec["cut"], left[:backward.start()], flags=re.I)[-1])
        for artifact, pattern in spec["artifacts"].items():
            if any(re.search(pattern, operand, re.I) for operand in operands):
                bindings.add(artifact + "On" + stream)
    return bindings


def _receiver_readback(spec, clauses):
    """Bind a receiver inspection and matching entry, allowing either reporting order."""
    roles = []
    for clause in clauses:
        invalid = (re.search(spec["denied"], clause, re.I) or re.search(spec["observationDenial"], clause, re.I)
                   or re.search(spec["otherObservationSource"], clause, re.I)
                   or re.search(spec["question"], clause, re.I))
        inspected = not invalid and _matches(spec["receiverRead"], clause)
        identity = (re.search(spec["idRole"], clause, re.I) and re.search(spec["originReceipt"], clause, re.I)
                    and re.search(spec["receiverRecordRelation"], clause, re.I))
        record = (re.search(spec["receiverRecordNoun"], clause, re.I)
                  or re.match(spec["receiverReference"], clause, re.I))
        entry = not invalid and (_matches(spec["receiverRecord"], clause) or (identity and record))
        original_query = inspected and re.search(spec["receiverQueryTarget"], clause, re.I)
        matching = _matches(spec["matchingResult"], clause) or re.search(spec["matchingIncoming"], clause, re.I)
        same_result = not invalid and record and matching
        roles.append((inspected, original_query, entry, same_result))
    for index, (inspected, original_query, _, _) in enumerate(roles):
        if not inspected:
            continue
        for _, _, original_entry, same_result in roles[max(0, index - 1):index + 2]:
            if original_entry or (original_query and same_result):
                return True
    return False


def _lookup_evidence(table, evidence):
    """Extract source, actor and action separately before asking whether a lookup still lacks information."""
    spec = table["lookupEvidence"]
    facts = set()
    original_event = False
    for statement in re.split(r"[.;!?]\s+|\n", evidence):
        retention = re.search(spec["discardContrast"], statement, re.I)
        if retention and not re.search(spec["denied"], statement[:retention.start()] + statement[retention.end():],
                                       re.I):
            facts.add("discardedStderr")
    clauses = [c for c in re.split(table["split"], evidence, flags=re.I) if c.strip()]
    want_first = any(re.search(spec["question"], c, re.I) and re.search(spec["wantFirst"], c, re.I) for c in clauses)
    projected = [_source_text(table, c) for c in clauses]
    if _receiver_readback(spec, _lookup_episode(table, projected)):
        attribution = table["confirmation"]["attribution"]
        outside = any(re.search(attribution["outsideInstance"], clause, re.I)
                      and re.search(attribution["sources"]["receiver"], clause, re.I) for clause in projected)
        facts.add("foreignReceiverSource" if outside else "retainedReceiverEntry")
    for clause, source in zip(clauses, projected):
        if re.search(spec["denied"], source, re.I) or re.search(spec["question"], source, re.I):
            original_event = False
            continue
        reference = spec["referencedSearch"]
        attribution = table["confirmation"]["attribution"]
        if (re.search(reference["reader"], source, re.I) and re.search(attribution["sourceByReference"], source, re.I)
                and re.search(attribution["lookupTargetRole"], source, re.I)):
            facts.update(fact for kind, fact in reference["sources"].items()
                         if re.search(attribution["sources"][kind], source, re.I))
        facts.update(_stream_artifacts(spec["sourceSlots"], source))
        receipt = re.search(spec["originReceipt"], source, re.I)
        for observation in spec["observations"]:
            if _matches(observation, source):
                facts.update(observation["add"])
        if re.search(spec["exportedDecisionToConsole"], source, re.I):
            facts.add("consoleDecisionExport")
        roles = {name for name in ("originalActor", "emission", "idRole", "runtimeActor", "configure",
                                   "consoleRole", "reader") if re.search(spec[name], source, re.I)}
        linked_event = original_event and re.search(spec["eventLink"], source, re.I)
        actor = "originalActor" in roles or receipt or linked_event or (want_first and re.search(
            spec["earlierActor"], source, re.I))
        declared = re.search(spec["declaredReceiptID"], source, re.I)
        if actor and ("idRole" in roles or declared) and ("emission" in roles or receipt or declared):
            identity = _entities(table, clause).get("correlation", {})
            if identity.get("value"):
                facts.update(("originalEmittedID", "hasID"))
        original_event = "originalActor" in roles or bool(receipt)
        if {"runtimeActor", "configure", "consoleRole"} <= roles and not re.search(spec["packageOnly"], source, re.I):
            facts.update(("consoleInstalled", "console"))
        if "reader" in roles and any(_file_read_operand(table, clause[:match.start()])
                                     for match in re.finditer(table["fileMentions"], source, re.I)):
            facts.add("readFileOperand")
    return facts


def _other_reader(spec, clause, event):
    actor = clause[:event.start()] if event else ""
    return (re.search(spec["foreignReader"], clause, re.I)
            or (re.search(spec["possessedReader"], actor, re.I)
                and not re.search(spec["firstPersonActor"], actor, re.I)
                and not re.search(spec["independentDevice"], actor, re.I)))


def _storage_lookup(table, evidence):
    """Relate a completed store query, the identifier searched and the returned full record."""
    spec = table["readbackPair"]
    attribution = table["confirmation"]["attribution"]
    evidence_spec = table["lookupEvidence"]
    reports, quoted = _report_clauses(table, [evidence])
    statements = [_report_roles(attribution, clause, quoted) for clause in _lookup_episode(table, reports[0])]
    originals = {value for roles, _ in statements for value in roles["declaredIdentifier"]}
    events = [(roles, scoped) for roles, scoped in statements
              if not re.search(evidence_spec["question"], scoped, re.I)
              and (not roles["declaredIdentifier"] or re.search(spec["query"], scoped, re.I)
                   or re.search(spec["returned"], scoped, re.I))]
    lookups = {}
    records = {}
    compared_original = set()
    durable_queries = set()
    foreign_comparisons = set()
    pending_at = -1
    intervening_status = set()
    foreign_reader = False
    for index, (roles, scoped) in enumerate(events):
        clause = _source_text(table, scoped)
        event = re.search(attribution["lookupPerformed"], clause, re.I) or re.search(
            attribution["resultActor"], clause, re.I)
        if _other_reader(attribution, clause, event):
            foreign_reader = True
            intervening_status.add(index)
            continue
        if re.search(attribution["detailSelf"], clause, re.I):
            foreign_reader = False
        if foreign_reader:
            continue
        if re.fullmatch(attribution["completedStatus"], clause, re.I):
            intervening_status.add(index)
            continue
        if re.search(attribution["detailPending"], clause, re.I):
            pending_at = index
            intervening_status.add(index)
            continue
        stages = attribution["rowStages"]
        if lookups and (re.match(stages["resultReference"], clause.strip(), re.I)
                        or re.search(stages["objectReference"], clause, re.I)):
            named = {kind for kind, pattern in attribution["sources"].items() if re.search(pattern, clause, re.I)}
            if named and "storage" not in named:
                records.clear()
                continue
        comparison = re.search(spec["identityComparison"], clause, re.I)
        compared_to = clause[comparison.end():] if comparison else ""
        if lookups and comparison and re.search(spec["foreignComparison"], compared_to, re.I):
            if not re.search(spec["otherSource"], clause, re.I):
                lookups[index] = (False, set())
                foreign_comparisons.add(index)
            continue
        if re.search(attribution["foreign"], clause, re.I) and re.search(attribution["reportedForeign"], clause, re.I):
            if lookups and not re.search(spec["otherSource"], clause, re.I):
                lookups[index] = (False, set())
            continue
        if _returned_result(attribution, clause.strip(), roles) in ("match", "miss", "mixed_match"):
            intervening_status.add(index)
        if re.search(spec["denied"], clause, re.I) or re.search(spec["otherSource"], clause, re.I):
            continue
        if (comparison and re.search(spec["originalComparison"], compared_to, re.I)
                and re.search(spec["equalComparison"], clause[comparison.start():], re.I)):
            compared_original.add(index)
        read = (re.search(spec["query"], clause, re.I) or re.search(evidence_spec["reportedRead"], clause, re.I)
                or (re.search(evidence_spec["reader"], clause, re.I)
                    and re.search(evidence_spec["readEvent"], clause, re.I)
                    and re.search(evidence_spec["independentReader"], clause, re.I)
                    and re.search(evidence_spec["actualRead"], clause, re.I)))
        if read and re.search(spec["source"], clause, re.I):
            if re.search(spec["durableSource"], clause, re.I):
                durable_queries.add(index)
            target = set(roles["lookupIdentifier"])
            if target and originals:
                lookups[index] = (target == originals and len(target) == 1, target)
            elif re.search(spec["original"], clause, re.I):
                lookups[index] = (True, target or originals)
            else:
                lookups[index] = (None, target)
        returned_record = (re.search(spec["returned"], clause, re.I)
                           or re.search(evidence_spec["returnedContainer"], clause, re.I))
        if re.search(spec["record"], clause, re.I) and returned_record:
            returned = set(roles["returnedIdentifier"])
            original = bool(re.search(evidence_spec["originalRow"], clause, re.I))
            records[index] = (returned, original, bool(re.search(spec["same"], clause, re.I)))
    if lookups:
        latest = max(lookups)
        valid, target = lookups[latest]
        if latest in foreign_comparisons:
            return "foreignStoreComparison"
        if valid is False:
            return "differentStoreLookup"
        different_row = False
        for position, (returned, original, same) in records.items():
            original = original or position in compared_original or (
                position + 1 in compared_original and position + 1 not in lookups)
            if not (returned or original or same):
                continue
            # Prefer the preceding lookup if a record sits between two separate reads.
            owner = next((i for i in (position, position - 1, position + 1) if i in lookups), None)
            # A pending status updates this attempt without starting another one.
            if (owner is None and position > latest
                    and all(i in intervening_status for i in range(latest + 1, position))):
                owner = latest
            if owner == latest and pending_at <= position:
                if valid is None and not original:
                    continue
                if returned and not target and not original:
                    continue
                if target and returned and returned != target:
                    different_row = True
                else:
                    return "linkedStoreReadback"
        if different_row:
            return "storageIDMismatch"
        if valid is not None:
            return "pendingStoreReadback"
        if latest in durable_queries and not any(
            re.search(spec["unknownTarget"], scope, re.I) for _, scope in statements
        ):
            return "durableStoreQuery"
    return None


def _collect_facts(table: Dict[str, Any], evidence: str) -> Set[str]:
    clauses = re.split(table["split"], evidence, flags=re.I)
    declarations = {clause: _declared_destination(table, clause.strip()) for clause in clauses}
    possible = any(kind == "possible" for kind in declarations.values())
    clauses = [clause for clause in clauses if declarations[clause] != "possible"]
    request_scopes = table["requestScopes"]
    requested = []
    for clause in clauses:
        for pattern in request_scopes["patterns"]:
            match = re.search(pattern, clause, re.I)
            if match and not re.search(request_scopes["negatedBefore"], clause[:match.start()], re.I):
                requested.append(re.split(request_scopes["cut"], match.group(1), flags=re.I, maxsplit=1)[0])
    destinations = [clause for clause in clauses if not re.search(table["destinationDenied"], clause, re.I)
                    and not re.search(table["nonOriginalCommand"], clause, re.I)]
    scopes = {"clause": clauses, "text": [evidence], "request": requested, "destination": destinations,
              "affirmative": _positive_destinations(table, destinations)}
    facts = set()
    declared = {declarations[clause] for clause in destinations}
    if "file" in declared or "jsonl" in declared:
        facts.add("originalFileDestination")
    if "file" in declared:
        facts.add("fileExporter")
    if possible:
        facts.update(("launchQuestion", "possibleDestination"))
    facts.update(declared - {None, "file", "jsonl"})
    for name, criterion in table["facts"].items():
        units = scopes[criterion["scope"]]
        if name == "sharedInput":
            equality = table["confirmation"]["attribution"]["rowStages"]["same"]
            units = [unit for unit in units
                     if not any(re.fullmatch(pattern, unit.strip(), re.I) for pattern in equality)]
        if any(_matches(criterion, unit) for unit in units):
            facts.add(name)
    return facts


def _entity(spec: Dict[str, Any], text: str, grammar: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Use the most specific supported source. Conflicting values stay unknown."""
    def expand_fragment(key: re.Match[str]) -> str:
        return grammar[key.group(1)]

    for tier in spec["tiers"]:
        values = set()
        ambiguous = False
        for expression in tier["patterns"]:
            pattern = re.sub(r"\{\{(\w+)\}\}", expand_fragment, expression)
            for match in re.finditer(pattern, text, re.I):
                if re.search(spec["negatedBefore"], text[:match.start()], re.I):
                    continue
                value = match.group(1).strip()
                if not value or any(re.search(test, value, re.I) for test in spec["reject"]):
                    continue
                values.add(value)
                if re.match(spec["ambiguousTail"], text[match.end():], re.I):
                    ambiguous = True
        if values:
            if len(values) != 1 or ambiguous:
                return {}
            return {"value": values.pop(), "fact": tier.get("fact", ""),
                    "independent": tier.get("independent", False)}
    return None


def _entities(table: Dict[str, Any], text: str) -> Dict[str, Dict[str, Any]]:
    values = {}
    for name, spec in table["entities"].items():
        source = text
        if spec.get("scope") == "clause":
            clauses = re.split(table["split"], text, flags=re.I)
            source = "\n".join(clause for clause in clauses if not re.search(spec["exclude"], clause, re.I))
        entity = None
        if spec.get("preferOutside"):
            clauses = re.split(table["split"], source, flags=re.I)
            direct = "\n".join(c for c in clauses if not re.search(spec["preferOutside"], c, re.I))
            if len(clauses) > 1:
                entity = _entity(spec, direct, table["entityGrammar"])
        if entity is None:
            entity = _entity(spec, source, table["entityGrammar"])
        if entity is not None:
            values[name] = entity
    return values


def _complete_check(table, facts):
    # Each source may have several possible checks. A source question still matters
    # when the same evidence supports checks at two distinct destinations.
    candidates = {}
    for step in table["completeChecks"]:
        if facts.issuperset(step["all"]) and facts.isdisjoint(step["none"]):
            candidates.setdefault(step["source"], step["action"])
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def _select(table: Dict[str, Any], facts: Set[str]) -> str:
    stream = table["requestedDemoStream"]
    goals = {name for fact, name in stream["goals"].items() if fact in facts or "asked" + name.title() in facts}
    if "uncertainArtifact" in facts and {"local", "hosted"} <= facts:
        return "ask_subject"
    if len(goals) == 1 and not facts.isdisjoint(stream["launch"]) and facts.isdisjoint(stream["incompatible"]):
        original = next(iter(goals))
        sink = original
        if stream["merges"][original] in facts:
            sink = "stderr" if original == "stdout" else "stdout"
        if stream["discarded"][sink] in facts:
            sink = "discarded"
        return stream["actions"][original][sink]
    for decision in table["decisions"]:
        alternatives = decision.get("any", [])
        if (facts.issuperset(decision.get("all", [])) and facts.isdisjoint(decision.get("none", []))
                and (not alternatives or not facts.isdisjoint(alternatives))):
            action = decision["action"]
            if action in table["skipClarificationForCheck"]:
                return _complete_check(table, facts) or action
            return action
    return _complete_check(table, facts) or table["defaultAction"]


def _node_register(inline, arguments, *, options=False):
    """Resolve package specifiers in Node runtime options; do not execute or expand arguments."""
    position = 0
    pending = ""
    state = ""
    while token := re.match(inline["optionsArgument" if options else "argument"], arguments[position:]):
        position += token.end()
        value = "".join(part.group(part.lastindex or 0)
                        for part in re.finditer(inline["optionsPart" if options else "argumentPart"], token.group(1)))
        if options:
            value = re.sub(r'\\(["\\])', r"\1", value)
        if pending:
            flag, operand, pending = pending, value, ""
        else:
            if not value.startswith("-") or value in ("-", "--"):
                break
            flag, equal, operand = value.partition("=")
            if flag not in inline["preloadFlags"] and flag not in inline["valueFlags"]:
                continue
            if not equal:
                pending = flag
                continue
        if flag in inline["loaderFlags"] and operand in inline["registerModules"] and not state:
            state = "loader"
        if flag in inline["preloadFlags"]:
            if options and operand.strip("\x27") in inline["registerModules"] and operand.startswith("\x27"):
                return "unexported"
            if operand.startswith(inline["package"] + "/") and operand not in inline["packageExports"]:
                return "unexported"
            if operand in inline["registerModules"]:
                state = "register"
    return state


def _command_register(inline, match):
    argv = _node_register(inline, match.string[match.end():])
    options = ""
    for assignment in re.finditer(inline["assignment"], match.group(1)):
        if assignment.group(1) == "NODE_OPTIONS":
            raw = next((v for v in assignment.groups()[1:] if v is not None), "")
            options = _node_register(inline, " " + raw, options=True)
    if "unexported" in (argv, options):
        return "unexported"
    if argv == "register" or options == "register":
        return "argv" if argv == "register" else "options"
    return "loader" if "loader" in (argv, options) else ""


def _before_capture(table, text):
    """Retain only application configuration that could precede the reported original capture."""
    spec = table["applicationSelection"]
    parts = re.split(f"({table['split']})", text, flags=re.I)
    captured = False
    pending = None
    for index in range(0, len(parts), 2):
        clause = parts[index]
        masked = re.sub(table["quoteSpans"], lambda m: "_" * len(m.group()), clause)
        calls = list(re.finditer(spec["callStart"], masked, re.I))
        after = re.search(spec["after"], masked, re.I)
        event = re.search(spec["captureEvent"], masked, re.I)
        if event and (_matches(table["excludeClauses"], masked)
                      or re.search(spec["none"], masked[:event.start()], re.I)):
            event = None
        continuation = bool(re.match(spec["orderedContinuation"], masked, re.I))
        if event and not after and pending is not None and (not calls or continuation):
            parts[pending] = "Before recording the decision, " + parts[pending]
        if calls:
            if re.search(spec["before"], masked, re.I):
                captured = False
            if captured:
                parts[index] = ""
            elif after or event:
                boundary = after or event
                earlier = [c for c in calls if c.start() < boundary.start()]
                later = [c for c in calls if c.start() > boundary.start()]
                # A trailing "after recording" qualifies the immediately preceding call. An
                # intervening sequence connector instead attaches it to the following call.
                connector = earlier and re.search(r"\b(?:then|next|afterwards?)\b",
                                                  masked[earlier[-1].end():boundary.start()], re.I)
                if after and earlier and not (later and connector):
                    earlier.pop()
                if earlier:
                    cutoff = calls[len(earlier)].start() if len(earlier) < len(calls) else boundary.start()
                    parts[index] = clause[:cutoff]
                    if event and not continuation and not re.search(spec["before"], masked, re.I):
                        parts[index] = "Before recording the decision, " + parts[index]
                else:
                    parts[index] = ""
        if clause.strip():
            if after or event or captured:
                pending = None
            elif calls and not (continuation and pending is not None):
                pending = index if re.search(spec["actor"], masked, re.I) else None
            elif not calls:
                pending = None
        if after or event:
            captured = True
    return "".join(parts)


def _python_call_span(table, clause):
    """Locate one balanced configuration call without evaluating its arguments."""
    spec = table["applicationSelection"]
    masked = re.sub(table["quoteSpans"], lambda m: "_" * len(m.group()), clause)
    start = re.search(spec["callStart"], masked, re.I)
    if not start:
        return None
    depth, begin = 0, start.end()
    for i in range(begin, len(masked)):
        char = masked[i]
        if char in "([{":
            depth += 1
        elif depth == 0 and char in ",)":
            if char == ")":
                break
        elif char in ")]}":
            depth -= 1
    else:
        return None
    return start, i


def _python_choice(table, clause):
    """Bind the public call to reported arguments without resolving names or evaluating source."""
    span = _python_call_span(table, clause)
    unknown = ("inlineUnknown", None)
    if not span:
        return unknown
    start, end = span
    method = "setup" if start.group().endswith("setup(") else "observe"
    source = method + "(" + clause[start.end():end + 1]
    try:
        call = ast.parse(source, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return unknown
    if not isinstance(call, ast.Call):
        return unknown
    spec = table["applicationSelection"]
    names = spec["setupParameters" if method == "setup" else "pythonParameters"]
    if len(call.args) > (len(names) if method == "setup" else 1):
        return unknown
    bound = dict(zip(names, call.args))
    for kw in call.keywords:
        if kw.arg not in names or kw.arg in bound:
            return unknown
        bound[kw.arg] = kw.value
    target = bound.get("exporter")
    if target is None:
        return None
    if "guardrail_packs" in bound and not isinstance(bound["guardrail_packs"], ast.Constant):
        return unknown
    if isinstance(target, ast.Constant):
        if target.value is None:
            return ("configOff" if method == "setup" else "pythonConsole", None)
        if method == "setup" or not isinstance(target.value, str):
            return unknown
        value = target.value
        if not value.lower().startswith(("http://", "https://")):
            for option in (bound[k] for k in ("token", "headers") if k in bound):
                if isinstance(option, ast.Constant) and option.value in (None, ""):
                    continue
                if not isinstance(option, ast.Dict) or option.keys:
                    return unknown
        if value in ("console", "memory"):
            return ("pythonConsole" if value == "console" else "inlineMemory", None)
        if value.lower().startswith(("http://", "https://")):
            return ("inlineHTTP" if _http_destination(value) else "invalidPythonWeb", None)
        if value.startswith("chain:") and value[6:].strip():
            return ("chainMemory" if value[6:] == ":memory:" else "chainStore"), None
        if re.match(r"^[A-Za-z][A-Za-z0-9_.-]+:", value):
            return unknown
        return ("pythonFile", value) if value.endswith(".jsonl") else unknown
    if not isinstance(target, ast.Call) or len(target.args) > 1:
        return unknown
    constructor = ast.unparse(target.func)
    parts = constructor.split(".")
    name = parts[-1]
    module = spec["pythonModules"].get(name)
    if not module or ".".join(parts[:-1]) not in ("", "briefcase", "briefcase.exporters", module):
        return unknown
    parameters = spec["pythonConstructors"].get(name)
    if not parameters:
        return unknown
    args = dict(zip(parameters, target.args))
    for kw in target.keywords:
        if kw.arg not in parameters or kw.arg in args:
            return unknown
        args[kw.arg] = kw.value
    first = args.get(parameters[0])
    value = first.value if isinstance(first, ast.Constant) else None
    if name == "MemoryExporter":
        valid = first is None or isinstance(first, ast.Constant) and (value is None or type(value) is int and value > 0)
        return ("inlineMemory", None) if valid else unknown
    if name == "ConsoleExporter":
        stream = ast.unparse(first) if first is not None else "None"
        if stream in ("None", "sys.stderr"):
            return ("pythonConsole", None)
        return ("consoleStdout", None) if stream == "sys.stdout" else unknown
    if not isinstance(value, str) or not value:
        return unknown
    if name == "JSONLFileExporter":
        return ("pythonFile", value)
    insecure = args.get("allow_insecure")
    if insecure is not None and not (isinstance(insecure, ast.Constant) and isinstance(insecure.value, bool)):
        return unknown
    accepted = _http_destination(value, allow_insecure=bool(insecure is not None and insecure.value))
    return ("inlineHTTP" if accepted else "invalidPythonWeb", None)


def _python_exporter_call(table, clause):
    """Normalize a credential-bearing call for replay, using only its argument role."""
    span = _python_call_span(table, clause)
    if not span:
        return clause
    choice = _python_choice(table, clause)
    if choice is None:
        return clause
    kind, path = choice
    canonical = {"inlineMemory": 'observe("memory")', "pythonConsole": 'observe("console")',
                 "configOff": "setup(None)", "consoleStdout": "setup(ConsoleExporter(sys.stdout))",
                 "inlineHTTP": 'observe("https://example.invalid")',
                 "invalidPythonWeb": 'observe("http://invalid.test")'}
    if kind == "pythonFile":
        call = "setup(JSONLFileExporter(" + json.dumps(path) + "))"
    else:
        call = canonical.get(kind, "observe(unverifiedExporterArgument)")
    start, end = span
    return clause[:start.start()] + "briefcase." + call + clause[end + 1:]


def _command_prefix(table: Dict[str, Any], raw_prefix: str) -> str:
    """Strip env, cd &&, and VAR=val launch wrappers before checking command context."""
    prefix = raw_prefix
    while True:
        stripped = re.sub(table["streamAssignmentPrefix"], "", prefix).rstrip()
        stripped = re.sub(table["launchPrefixTokens"], "", stripped).rstrip()
        if stripped == prefix:
            return stripped.strip()
        prefix = stripped


def _original_commands(table: Dict[str, Any], text: str) -> str:
    """Keep an original launch and its arguments, without attributing later shell commands to it."""
    text = _before_capture(table, text)
    inherited_register = _shell_matches(table, text)
    lines = []
    fence = ""
    exclude = False
    example_heading = None
    for line in text.splitlines():
        marker = re.fullmatch(table["fenceBoundary"], line)
        if fence:
            # A closer must use the opener's character, be at least as long and have no info string.
            if marker and marker.group(1).startswith(fence) and not marker.group(2).strip():
                fence, exclude = "", False
            elif not exclude and not re.match(table["fenceComment"], line):
                lines.append(line)
            continue
        if marker:
            fence = marker.group(1)
            exclude = example_heading is not None
            if example_heading is not None:
                index, start = example_heading
                lines[index] = lines[index][:start]
                example_heading = None
            continue
        if example_heading is not None and re.match(table["fenceComment"], line):
            continue
        if line.strip():
            cue = re.search(table["nonOriginalCommand"], line, re.I)
            example_heading = (len(lines), cue.start()) if cue else None
        lines.append(line)
    text = "\n".join(lines)
    parts = re.split(f"({table['commandClauseSplit']})", text, flags=re.I)
    previous = None
    for index in range(0, len(parts), 2):
        clause = parts[index]
        if not clause.strip():
            continue
        if previous is not None and re.search(table["disownPreviousCommand"], clause, re.I):
            parts[previous] = " original exporter unknown "
        previous = index if re.search(table["launchCommand"], clause, re.I) else None
    example_next = False
    for index in range(0, len(parts), 2):
        clause = parts[index]
        launch = re.search(table["launchCommand"], clause, re.I)
        if launch:
            boundary = next((match for match in re.finditer(table["commandToken"], clause[launch.start():])
                             if match.group(1)), None)
            if boundary:
                parts[index] = clause[:launch.start() + boundary.start()]
        hypothetical = re.search(table["nonOriginalCommand"], clause, re.I)
        candidate = re.search(table["inlineNode"]["wrapperCommand"], clause) or re.search(
            table["inlineNode"]["command"], clause)
        prefix = clause[:candidate.start()] if candidate else ""
        owner = table["launchOwner"]
        if candidate and re.search(owner["other"], prefix, re.I):
            parts[index] = " original exporter unknown "
            continue
        original = re.fullmatch(table["commandContext"], _command_prefix(table, prefix), re.I) and re.search(
            table["launchAttribution"], prefix, re.I)
        if launch and example_next and not original:
            parts[index] = " original exporter unknown "
            example_next = False
            continue
        if clause.strip():
            example_next = bool((hypothetical and not launch) or
                                (example_next and re.match(table["exampleContinuation"], clause, re.I)))
        streams: Dict[str, Tuple[str, int]] = {"1": ("1", -1), "2": ("2", -1)}
        redirected = set()
        if launch and re.search(table["commandExampleTail"], clause[launch.end():], re.I):
            parts[index] = clause[:launch.start()] + " "
            continue
        if launch and not hypothetical:
            prefix = _command_prefix(table, clause[:launch.start()])
            if (re.fullmatch(table["commandContext"], prefix, re.I)
                    or re.fullmatch(table["originalCommandPrefix"], prefix, re.I)):
                operands = list(re.finditer(table["streamSinkToken"], parts[index][launch.end():]))
                for sink in operands:
                    if sink.group(2) is None:
                        continue
                    dest = sink.group(2)
                    targets = ("1", "2") if sink[1] == "&" else (sink[1] or "1",)
                    value = (streams[dest[1:]] if dest in ("&1", "&2") else
                             ("null" if dest.strip("\"'") == "/dev/null" or dest == "&-" else targets[0], sink.start()))
                    for descriptor in targets:
                        streams[descriptor] = value
                        redirected.add(descriptor)
                # Conceal each literal null sink from later substring selectors.
                # Only the final descriptor state is authoritative.
                for sink in reversed(operands):
                    if sink[2] and sink[2].strip("\"'") == "/dev/null":
                        start, end = sink.span(2)
                        parts[index] = (parts[index][:launch.end() + start] + "stream_sink"
                                        + parts[index][launch.end() + end:])
        if hypothetical and launch:
            parts[index] = clause[:hypothetical.start()]
        else:
            wrapper = re.search(table["inlineNode"]["wrapperCommand"], parts[index])
            active_wrapper = wrapper and re.fullmatch(
                table["commandContext"], _command_prefix(table, parts[index][:wrapper.start()]), re.I
            )
            command = None if active_wrapper else re.search(table["inlineNode"]["command"], parts[index])
            if command and (not re.fullmatch(table["commandContext"],
                                             _command_prefix(table, parts[index][:command.start()]), re.I)
                            or not (_command_register(table["inlineNode"], command) or inherited_register)):
                prefix = parts[index][:command.start()]
                parts[index] = prefix
        for descriptor, name in (("1", "stdout"), ("2", "stderr")):
            if descriptor in redirected and streams[descriptor][0] == "null":
                parts[index] += ". " + name + " was discarded"
        if redirected and streams["1"] == streams["2"] and streams["1"][0] in ("1", "2"):
            direction = "stderr into stdout" if streams["1"][0] == "1" else "stdout into stderr"
            parts[index] += ". The launcher redirected " + direction + ". shell descriptors share their final sink"
        elif streams["2"] == ("1", -1) and streams["1"] != ("1", -1):
            parts[index] += ". original stdout descriptor carries SDK stderr"
        elif streams["1"] == ("2", -1) and streams["2"] != ("2", -1):
            parts[index] += ". original stderr descriptor carries application stdout"
    return "".join(parts)


def _scoped(table: Dict[str, Any], text: str) -> str:
    clauses = re.split(table["split"], text, flags=re.I)
    relevant = [clause for clause in clauses if not _matches(table["excludeClauses"], clause)]
    return text if len(relevant) == len(clauses) else "\n".join(relevant)


def _sensitive(table: Dict[str, Any], text: str) -> bool:
    spec = table["sensitiveInput"]
    general = re.sub(table["privateJobMarker"]["declaration"], "", text, flags=re.I)
    return bool(re.search(spec["pattern"], text, re.I) or re.search(spec["privateLabel"], general, re.I))


def _shell_matches(table: Dict[str, Any], launch: str) -> bool:
    return _matches(table["shell"], launch) and any(
        _matches(table["shellContinuity"], clause) for clause in re.split(table["split"], launch, flags=re.I)
    )


def _runtime_names(table, clauses):
    return {name for name, pattern in table["runtimeSource"].items() for clause in clauses
            if not re.search(table["runtimeInspection"], clause, re.I)
            and not re.search(table["runtimeDenied"], clause, re.I)
            and re.search(pattern, clause, re.I)}


def _execution_evidence(table, source, inherited=None, guide_origin=None):
    """Resolve launch and explicit application evidence identically for a question or its clarification."""
    inline = table["inlineNode"]
    clauses = re.split(table["split"], _scoped(table, source), flags=re.I)
    runtime = _runtime_names(table, clauses) & {"Python", "Node"}
    commands = []
    wrapper_choices = set()
    wrapper_receivers = set()
    wrapper_facts = set()
    ambient = (inherited or {}).get("REGISTER_FROM_NODE_OPTIONS")
    for clause in clauses:
        wrapper = re.search(inline["wrapperCommand"], clause)
        if wrapper and not re.fullmatch(
            table["commandContext"], _command_prefix(table, clause[:wrapper.start()]), re.I
        ):
            wrapper = None
        if wrapper:
            prefix, flags, child_path = wrapper.groups()
            child = re.split(r"[/\\]", child_path.strip("\"'"))[-1].lower()
            settings = {match.group(1): next((v for v in match.groups()[1:] if v is not None), "")
                        for match in re.finditer(inline["assignment"], prefix)}
            settings = {**(inherited or {}), **settings}
            spec = inline["wrapperSettings"]
            destination = None
            allow_uninstrumented = False
            invalid_flag = False
            for option in re.finditer(inline["wrapperOption"], flags):
                name, operand = option.groups()
                if name == "--allow-uninstrumented":
                    allow_uninstrumented = True
                if name in spec["flags"] and operand is not None:
                    value = operand.strip("\"'")
                    if name in ("--capture-content", "--dedupe"):
                        invalid_flag |= value not in spec["content" if name == "--capture-content" else "dedupe"]
                    if value:
                        settings[spec["flags"][name]] = value
                        if name == "--to":
                            destination = operand
            from briefcase._observe import _plugin_name
            from briefcase.cli.exec_commands import _capture_configuration_problem

            if invalid_flag or _capture_configuration_problem(settings):
                wrapper_facts.add("wrapperRejected")
            choice = settings.get("BRIEFCASE_EXPORTER", "").strip()
            endpoint = next((settings[k].strip() for k in inline["endpoints"] if settings.get(k, "").strip()), "")
            protocol = (settings.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL")
                        or settings.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "").strip().lower()
            reserved = choice.lower() in table["wrapperReserved"]
            if reserved and choice not in ("memory", "console") and choice.lower() not in ("otlp", "otel"):
                wrapper_facts.add("wrapperRejected")
            otlp = choice.lower() in ("otel", "otlp") or (not choice and bool(endpoint))
            if otlp and ((protocol and protocol not in inline["wrapperProtocols"])
                         or (endpoint and not _http_destination(endpoint, allow_insecure=True))):
                wrapper_facts.add("wrapperRejected")
            direct_url = choice.lower().startswith(("http://", "https://"))
            direct_valid = (_http_destination(choice) if child.startswith(("python", "pypy"))
                            else _node_endpoint(choice, allow_insecure=False)) if direct_url else False
            if direct_valid:
                wrapper_receivers.add(choice)
            if direct_url and not _http_destination(choice, allow_insecure=True):
                wrapper_facts.add("wrapperRejected")
            builtin = (reserved or otlp or direct_url or choice.endswith(".jsonl")
                       or (choice.startswith("chain:") and choice[6:].strip()))
            if choice and not builtin and _plugin_name(choice) is None:
                wrapper_facts.add("wrapperRejected")
            if child.startswith(("python", "pypy")):
                from briefcase.cli.exec_commands import blocking_python_flags

                args = [part.group(1).strip("\"'") for part in re.finditer(inline["argument"], clause[wrapper.end():])]
                if blocking_python_flags([child, *args]):
                    wrapper_facts.add("pythonUninstrumented" if allow_uninstrumented else "wrapperRejected")
                runtime.add("Python")
                kind = {"console": "pythonConsole", "memory": "inlineMemory"}.get(choice)
                if otlp:
                    disabled = settings.get("OTEL_SDK_DISABLED", "").strip().lower() == "true"
                    kind = "disabled" if disabled else "inlineOTLP"
                elif direct_url:
                    kind = "inlineHTTP" if _http_destination(choice) else "invalidPythonWeb"
                elif choice.startswith("chain:") and choice[6:].strip():
                    kind = "chainMemory" if choice[6:] == ":memory:" else "chainStore"
                elif re.match(r"^[A-Za-z][A-Za-z0-9_.-]+:", choice):
                    kind = "inlineUnknown"
                elif choice.endswith(".jsonl"):
                    kind = "pythonFile"
                wrapper_choices.add((kind or "inlineUnknown", choice if kind == "pythonFile" else None))
                continue
            runtime.add("Node")
            assigned = "BRIEFCASE_EXPORTER=" + destination + " " if destination else ""
            clause = prefix + "BRIEFCASE_AUTO=1 " + assigned + child + clause[wrapper.end():]
        previous_count = len(commands)
        for match in re.finditer(inline["command"], clause):
            if (_command_register(inline, match) or ambient) and re.fullmatch(
                table["commandContext"], _command_prefix(table, clause[:match.start()]), re.I
            ):
                commands.append(match)
        if wrapper and len(commands) == previous_count:
            wrapper_choices.add(("inlineUnknown", None))
    selection = table["applicationSelection"]
    choices: Set[Tuple[str, Optional[str]]] = set()
    application_clauses: List[str] = []
    for clause in clauses:
        continuation = re.match(selection["orderedContinuation"], clause, re.I)
        if continuation and application_clauses and re.search(selection["callStart"], application_clauses[-1], re.I):
            application_clauses[-1] += " and then " + clause[continuation.end():]
        elif clause.strip():
            application_clauses.append(clause.strip())
    python_choice = None
    for clause in application_clauses:
        worker_call = re.search(selection["workerActor"], clause, re.I)
        before_capture = re.search(selection["before"], clause, re.I) and re.search(selection["actor"], clause, re.I)
        assertion = re.sub(table["quoteSpans"], " ", clause)
        if (worker_call or before_capture) and not re.search(selection["none"], assertion, re.I):
            calls = list(re.finditer(selection["callStart"], re.sub(
                table["quoteSpans"], lambda m: "_" * len(m.group()), clause), re.I))
            if len(calls) > 1:
                if not all(re.search(selection["orderedNext"], clause[prior.end():later.start()], re.I)
                           for prior, later in zip(calls, calls[1:])):
                    choices.add(("inlineUnknown", None))
                    continue
            qualified = re.search(r"\bbriefcase\.(?:observe|setup)\(", clause)
            python = runtime == {"Python"} or (runtime != {"Node"} and qualified)
            if python:
                for call in calls:
                    candidate = _python_choice(table, clause[call.start():])
                    if candidate is not None:
                        python_choice = candidate
                    elif call.group().endswith("observe("):
                        empty_environment = any(re.fullmatch(selection["noExporterEnvironment"], item, re.I)
                                                for item in clauses)
                        python_choice = ("pythonConsole", None) if empty_environment and not wrapper_choices else None
                continue
            if len(calls) > 1:
                clause = clause[:calls[0].start()] + clause[calls[-1].start():]
            literal = re.search(selection["value"], clause, re.I)
            instance = re.search(selection["instance"], clause, re.I)
            path = None
            if literal:
                value = next(x for x in literal.groups() if x is not None)
                kind = {"memory": "inlineMemory", "console": "inlineConsole"}.get(value, "inlineUnknown")
                if value.endswith(".jsonl") and "://" not in value:
                    kind, path = "inlineFile", value
                elif value.lower().startswith(("http://", "https://")):
                    python = runtime == {"Python"}
                    python_valid = _http_destination(value)
                    node_valid = _node_endpoint(value, allow_insecure=False)
                    if len(runtime) != 1 and python_valid != node_valid:
                        kind = "inlineUnknown"
                    else:
                        accepted = python_valid if python else node_valid
                        kind = "inlineHTTP" if accepted else ("invalidPythonWeb" if python else "inlineStartup")
                if runtime == {"Python"}:
                    kind = {"inlineConsole": "pythonConsole", "inlineFile": "pythonFile"}.get(kind, kind)
            elif instance:
                kind = selection["constructors"].get(instance.group(1), "unknownWorkerExporter")
                value = next((part for part in instance.groups()[1:] if part is not None), None)
                if kind == "inlineFile":
                    path = value
                elif kind in ("inlineHTTP", "inlineOTLP") and value is None:
                    kind = "inlineStartup" if clause[instance.end():].lstrip().startswith(")") else "inlineUnknown"
                elif kind in ("inlineHTTP", "inlineOTLP") and value is not None:
                    insecure = re.search(selection["insecureOption"], clause[instance.end():])
                    if not _node_endpoint(value, allow_insecure=bool(insecure)):
                        kind = "inlineStartup"
            elif "observe(unverifiedExporterArgument)" in clause:
                kind = "inlineUnknown"
            elif worker_call and re.search(selection["argument"], clause, re.I):
                kind = "unknownWorkerExporter"
            else:
                continue
            choices.add((kind, path))
    if python_choice:
        choices.add(python_choice)
    if guide_origin is not None and not choices and len(wrapper_receivers) == 1 and not wrapper_facts:
        guide_origin.receivers.update(wrapper_receivers)
    if wrapper_choices or any(re.search(inline["wrapperCommand"], clause) for clause in clauses):
        if any(re.search(table["wrapperFailed"], clause, re.I) for clause in clauses):
            wrapper_facts.add("wrapperRejected")
    if choices:
        wrapper_facts.add("applicationExporterSelected")
        wrapper_facts.discard("pythonUninstrumented")
    return commands, choices or wrapper_choices, wrapper_facts


def _report_roles(spec, clause, quoted_values):
    """Compare complete declared identifiers, retaining the surrounding source and observation language."""
    scope = list(clause)
    roles = {}
    for role in ("declaredIdentifier", "lookupIdentifier", "returnedIdentifier"):
        values = []
        for first in re.finditer(spec[role], clause, re.I):
            match = first
            offset = 0
            while match:
                start, end = match.span(1)
                value = match.group(1)
                values.append(quoted_values.get(value, value))
                scope[offset + start:offset + end] = " " * (end - start)
                offset += match.end()
                match = re.match(spec["additionalIdentifier"], clause[offset:], re.I)
        roles[role] = values
    return roles, "".join(scope)


def _report_files(table, clause, quoted_values):
    values = set()
    for match in re.finditer(table["fileMentions"], clause, re.I):
        token = next(v for v in match.groups() if v is not None)
        path = quoted_values.get(token, token)
        directory = re.match(table["confirmation"]["attribution"]["operandDirectory"], clause[match.end():], re.I)
        if directory and not re.match(r"^(?:[/\\]|[A-Za-z]:)", path):
            base = quoted_values.get(directory.group(1), directory.group(1)).rstrip("/\\")
            path = base + "/" + path.removeprefix("./")
        values.add(path)
    return values


def _instance_operand(spec, match, clause):
    value = match.group(1)
    if re.fullmatch(spec["nonInstance"], value, re.I):
        return False
    prefix = clause[match.start():match.start(1)]
    return (value.startswith("quoted:") or re.search(r"\b(?:named|called)\s+$", prefix, re.I)
            or re.match(spec["knownInstanceFollower"], clause[match.end():].strip(), re.I))


def _source_instances(table, clause, quoted):
    spec = table["confirmation"]["attribution"]
    instances = {"jsonl": _report_files(table, clause, quoted)}
    for source, pattern in spec["namedInstances"].items():
        instances[source] = {quoted.get(m.group(1), m.group(1)) for m in re.finditer(pattern, clause, re.I)
                             if _instance_operand(spec, m, clause)}
    return instances


def _report_clauses(table, turns):
    quoted_ids = {}
    quoted_values = {}
    prefix = "quoted:"
    while any(prefix in (turn or "") for turn in turns):
        prefix += "q:"

    def alias(value):
        if value not in quoted_ids:
            local_file = value.lower().endswith(".jsonl") and "://" not in value
            token = prefix + str(len(quoted_ids)) + (".jsonl" if local_file else "")
            quoted_ids[value] = token
            quoted_values[token] = value
        return quoted_ids[value]

    def url_alias(match):
        raw = match.group()
        value = raw.rstrip(".,;!?")
        return alias(value) + raw[len(value):]

    spec = table["confirmation"]["attribution"]
    reports = []
    for turn in turns:
        text = re.sub(table["quoteSpans"], lambda match: alias(match.group(match.lastindex)), turn or "")
        text = re.sub(spec["reportURL"], url_alias, text, flags=re.I)
        text = re.sub(spec["identifierField"], lambda match: match.group(1) + " ID", text, flags=re.I)
        clauses = re.split(spec["split"], text, flags=re.I)
        clauses = [part for clause in clauses for part in (
            re.split(spec["reportCoordination"], clause, flags=re.I)
            if re.search(spec["declaredIdentifier"], clause, re.I) else [clause]
        )]
        separated = []
        for clause in clauses:
            identity = re.search(spec["declaredIdentifier"], clause, re.I)
            tail = re.match(spec["declarationTail"], clause[identity.end():], re.I) if identity else None
            suffix = clause[identity.end():] if identity else ""
            independent = identity and re.fullmatch(
                spec["independentDeclarationPrefix"], clause[:identity.start()], re.I
            )
            remainder = suffix.strip() and not re.fullmatch(spec["roleTail"], suffix, re.I)
            if identity and remainder and (tail or independent):
                separated.extend([clause[:identity.end()], suffix[tail.end():] if tail else suffix])
            else:
                separated.append(clause)
        clauses = separated
        for index, clause in enumerate(clauses):
            stripped_clause = clause.strip()
            if (re.fullmatch(spec["rowStages"]["singleNamed"], stripped_clause, re.I)
                    or re.fullmatch(spec["rowStages"]["definiteSingleNamed"], stripped_clause, re.I)):
                continue
            for production in spec["reportProductions"]:
                parsed = re.fullmatch(production["pattern"], clause, re.I)
                if parsed:
                    clauses[index] = re.sub(r"\$(\d+)", lambda m: parsed[int(m[1])], production["canonical"])
                    break
        reports.append(clauses)
    return reports, quoted_values


@dataclass
class _GuideOrigin:
    receivers: Set[str] = field(default_factory=set)
    files: Set[str] = field(default_factory=set)
    identifier: Optional[str] = None


def _report_identities(table, reports, quoted_values):
    spec = table["confirmation"]["attribution"]
    original_ids = set()
    shared_ids = set()
    last_declared = set()
    shared_unspecified = False
    for clauses in reports:
        for clause in clauses:
            roles, scope = _report_roles(spec, clause, quoted_values)
            if roles["declaredIdentifier"]:
                last_declared = set(roles["declaredIdentifier"])
            if re.search(spec["sharedIdentifier"], clause, re.I):
                literal = re.search(spec["sharedValue"], clause, re.I)
                if literal:
                    shared_ids.add(quoted_values.get(literal.group(1), literal.group(1)))
                elif not re.search(r"\bticket\b", scope, re.I):
                    shared_ids.update(last_declared)
                    shared_unspecified |= not bool(last_declared)
            if re.search(spec["originalMarker"], scope, re.I) and not re.search(spec["uncertain"], scope, re.I):
                original_ids.update(roles["declaredIdentifier"])
                identity = _entities(table, clause).get("correlation", {})
                if identity.get("independent") and identity.get("value"):
                    original_ids.add(quoted_values.get(identity["value"], identity["value"]))
    return original_ids, shared_ids, shared_unspecified


def _permitted_continuation(spec, clause):
    """Require a complete supported statement; an arbitrary trailing qualifier is material."""
    patterns = _continuation_patterns(tuple(spec["continuationGrammar"].items()), tuple(spec["permittedContinuation"]))
    pieces = re.split(spec["resultClauseSplit"], clause.strip(), flags=re.I)
    return all(any(pattern.fullmatch(piece.strip()) for pattern in patterns) for piece in pieces)


@lru_cache(maxsize=24)
def _continuation_patterns(fragments, expressions):
    # The rules use the same named grammar fragments as the browser, in declaration order.
    symbols = {}
    for key, expression in fragments:
        symbols[key] = "(?:" + re.sub(r"\{\{(\w+)\}\}", lambda m: symbols[m[1]], expression) + ")"
    return [re.compile(re.sub(r"\{\{(\w+)\}\}", lambda m: symbols[m[1]], pattern), re.I)
            for pattern in expressions]


def _located_results(table, reports, quoted):
    """Associate a reported record with its location independently of the requested source."""
    spec = table["confirmation"]["attribution"]
    language = table["lookupLanguage"]["location"]
    # Both positive and negative observations belong to a source. An exclusive
    # match at one source can coexist with a separately established miss at another.
    at, unresolved = set(), set()
    exclusive = {"matched": set(), "no-match": set()}
    linked = {"matched": set(), "no-match": set()}
    completed = {"matched": set(), "no-match": set()}
    owner = set()
    for report in reports:
        for clause in report:
            roles, scope = _report_roles(spec, clause, quoted)
            named = {key for key, pattern in spec["sources"].items() if re.search(pattern, scope, re.I)}
            if any(re.fullmatch(table["lookupLanguage"]["phraseRoles"][condition], scope.strip(), re.I)
                   for condition in ("inactiveInspection", "unreadDownstream")):
                continue
            if named and re.search(language["phase"], scope, re.I):
                owner = named
            acquisition = re.search(language["phase"], scope, re.I) and _accounted_read(
                table, clause, roles["lookupIdentifier"]
            )
            disowned = re.search(spec["reportedForeign"], scope, re.I) and re.search(spec["foreign"], scope, re.I)
            locator = re.fullmatch(table["fileMentions"], clause.strip(), re.I)
            neutral = (acquisition or disowned or locator or _context_statement(table, clause)
                       or re.fullmatch(language["sourceQuestion"], scope.strip(), re.I)
                       or re.fullmatch(language["neutralSource"], scope.strip(), re.I)
                       or re.fullmatch(spec["reportIntent"], scope.strip(), re.I))
            negative = bool(re.search(language["negative"], scope, re.I))
            polarity = "no-match" if negative else "matched"
            restriction = re.sub(language["quantity"], " ", scope, flags=re.I)
            if named and not neutral:
                # An unclassified competing source cannot supply the selected source's observation.
                unresolved.update(named)
                if re.search(language["exclusive"], restriction, re.I):
                    exclusive[polarity].update(named)
            if re.search(language["exclude"], scope, re.I):
                continue
            if not negative and not (re.search(language["object"], scope, re.I)
                                     and re.search(language["result"], scope, re.I)):
                continue
            located = named or owner
            if len(located) != 1:
                continue
            at.update(located)
            if re.search(language["completedRead"], scope, re.I):
                completed[polarity].update(located)
            owner = located
            if negative or re.search(language["link"], scope, re.I):
                linked[polarity].update(located)
            if named and re.search(language["exclusive"], restriction, re.I):
                exclusive[polarity].update(named)
    return at, exclusive, linked, unresolved, completed


@dataclass(frozen=True)
class _LookupAccount:
    source: str
    result: str
    accounted: bool
    disputed: bool
    unknown_clause: bool


@lru_cache(maxsize=2)
def _role_lexicon(lexemes):
    return re.compile(r"(?<![\w-])(?:" + "|".join(f"(?P<{key}>{pattern})" for key, pattern in lexemes)
                      + r")(?![\w-])", re.I)


def _phrase_observation(table, turns):
    """Attribute only complete clauses whose noun and verb roles have a defined relation."""
    spec = table["lookupLanguage"]["phraseRoles"]
    lex = _role_lexicon(tuple(tuple(item) for item in spec["lexemes"]))
    facts = set()
    ids = set()
    files = set()
    outcomes = []
    unknown = False
    for turn in turns:
        for clause in re.split(spec["split"], turn or "", flags=re.I):
            if not clause.strip():
                continue
            tokens = []
            cursor = 0
            values = {}
            for match in lex.finditer(clause):
                if clause[cursor:match.start()].strip(" ,"):
                    tokens.append("?")
                key = match.lastgroup
                if key != "IGNORE":
                    tokens.append(key)
                    value = match.group()
                    if key == "RECEIPTIDVALUE":
                        declaration = re.fullmatch(spec["receiptValue"], value, re.I)
                        if not declaration or re.fullmatch(spec["unsupportedValue"], declaration[1].strip('"“”'), re.I):
                            tokens[-1] = "?"
                    if key in ("TARGET", "MARKER"):
                        value = re.sub(spec["valuePrefix"], "", value, flags=re.I).strip('"“”')
                        if re.fullmatch(spec["unsupportedValue"], value, re.I):
                            tokens[-1] = "?"
                    values.setdefault(key, []).append(value)
                cursor = match.end()
            if clause[cursor:].strip(" ,"):
                tokens.append("?")
            encoded = " ".join(tokens)
            roles = next((facts for shape, facts in spec["shapes"].items() if re.fullmatch(shape, encoded)), None)
            if roles is None:
                unknown = True
                attribution = re.sub(spec["candidatePopulation"], "", clause, flags=re.I)
                if re.search(spec["denial"], attribution, re.I) and re.search(spec["sourceNoun"], attribution, re.I):
                    facts.add("unresolvedProvenance")
                continue
            facts.update(roles)
            if ("consoleDemo" in roles and ("BIND" in values or "AUTHORRAN" in values)
                    and re.match(spec["possessiveSubject"], clause, re.I)):
                facts.add("personalConsoleDemo")
            if any("jsonl" in value.lower() for value in values.get("ORIGINALFILE", [])):
                facts.add("jsonl")
            if "source" in roles:
                facts.add("receiver" if "RECEIVER" in values else "storage")
            if "target" in roles:
                ids.update(values.get("TARGET", []))
                for declaration in values.get("RECEIPTIDVALUE", []):
                    label = re.fullmatch(spec["receiptValue"], declaration, re.I)
                    if label:
                        ids.add(label[1].strip('"“”'))
                for apposition in values.get("RECEIPTAPP", []):
                    target = re.match(spec["appositiveValue"], apposition)
                    if target:
                        ids.add(target[1].strip('"“”'))
            files.update(values.get("FILE", []))
            outcomes.extend(role for role in roles if role in ("match", "miss", "unlinked"))
    if "corroborates" in facts and outcomes == ["unlinked"]:
        outcomes = ["match"]
    return facts, ids, files, outcomes, unknown


def _id_possession(table, clause):
    return re.fullmatch(table["confirmation"]["attribution"]["backgroundRoles"]["originalIDPossession"],
                        clause.strip(), re.I)


def _lookup_background(table, clause):
    background = table["confirmation"]["attribution"]["backgroundRoles"]
    clause = clause.strip()
    if (_id_possession(table, clause) or any(re.fullmatch(background[name], clause, re.I)
                                             for name in ("inheritedLaunch", "locationQuestion",
                                                          "unspecifiedDestination", "unknownOriginPath"))
            or re.fullmatch(table["facts"]["originalFileDestination"]["all"][0], clause, re.I)
            or _declared_destination(table, clause)):
        return True
    # A whole original launch is context. Mixed clauses can still qualify the
    # read, so require both the recognized launch prefix and complete command.
    launch = (re.search(table["inlineNode"]["wrapperCommand"], clause)
              or re.search(table["inlineNode"]["command"], clause))
    return bool(launch and re.fullmatch(table["commandContext"], _command_prefix(table, clause[:launch.start()]), re.I)
                and re.fullmatch(table["commandBackgroundTail"], clause[launch.end():], re.I))


def _lookup_episode(table, clauses):
    """Retain the ordered observations and qualifications separately from pure launch and locator statements."""
    return [clause for clause in clauses if clause.strip() and not _lookup_background(table, clause)]


def _lookup_account(table, turns):
    """Consume a firsthand lookup as source, search target, coverage and result roles."""
    grammar = table["lookupLanguage"]
    productions = grammar["productions"]
    patterns = _continuation_patterns(tuple(grammar["fragments"].items()), tuple(r["pattern"] for r in productions))
    facts = set()
    unknown = False
    seen_results = []
    identifiers = set()
    files = set()
    values, paths = _continuation_patterns(tuple(grammar["fragments"].items()), (grammar["targetValue"], "{{name}}"))
    for turn in turns:
        for sentence in re.split(grammar["sentences"], turn or ""):
            if not sentence.strip():
                continue
            parts = re.split(grammar["clause"], sentence.strip(), flags=re.I)
            for index, clause in enumerate(_lookup_episode(table, parts)):
                if index and re.match(grammar["implicit"], clause, re.I):
                    clause = "I " + clause
                if index:
                    clause = re.sub(grammar["investigator"], "I investigated ", clause, flags=re.I)
                role = next((r for r, pattern in zip(productions, patterns) if pattern.fullmatch(clause.strip())), None)
                if role is None:
                    unknown = True
                    # A comma adjunct may leave a source or target recognizable for routing,
                    # while the complete sentence remains ineligible to authorize a claim.
                    segments = clause.split(",")
                    role = next((r for segment in segments for r, pattern in zip(productions, patterns)
                                 if len(segments) > 1 and ("reader" in r["facts"] or "target" in r["facts"])
                                 and pattern.fullmatch(segment.strip())), None)
                    if role is None:
                        continue
                if "target" in role["facts"] and not re.search(grammar["originalTarget"], clause, re.I):
                    unknown = True
                    continue
                facts.update(role["facts"])
                if "target" in role["facts"]:
                    identifiers.update(next(value for value in match.groups() if value is not None)
                                       for match in values.finditer(clause))
                if "jsonl" in role["facts"]:
                    files.update(match.group() for match in paths.finditer(clause))
                seen_results.extend(set(role["facts"]).intersection(("match", "miss", "unlinked", "matchedQuery")))
    if "matchedQuery" in facts:
        query_result = "match" if "usedTarget" in facts else "unlinked"
        seen_results = [query_result if item == "matchedQuery" else item for item in seen_results]
    sources = facts.intersection(("jsonl", "receiver", "storage"))
    if "linkedTarget" in facts or "missingComparison" in facts and seen_results == ["unlinked"]:
        facts.add("target")
    if len(sources) != 1 or not {"reader", "origin", "target"} <= facts:
        return None
    source = sources.pop()
    invalid_target = any(re.search(rule, value, re.I) for value in identifiers
                         for rule in table["entities"]["correlation"]["reject"])
    disputed = (invalid_target or len(identifiers) > 1 or len(files) > 1 or len(seen_results) > 1
                or (source == "storage" and "unreadStorage" in facts))
    result = seen_results[0] if len(seen_results) == 1 else "unknown"
    accounted = not unknown and not disputed and (result != "miss" or "complete" in facts)
    return _LookupAccount(source, result, accounted, disputed, unknown)


def _returned_result(spec, clause, roles):
    """Parse the returned object independently from the reader's lookup target."""
    grammar = spec["resultOperand"]
    if re.fullmatch(spec["rowStages"]["unlinkedIdentifier"], clause, re.I):
        return "unlinked_record"
    head = re.match(grammar["head"], clause, re.I)
    if not head:
        return None
    fragments = tuple(spec["continuationGrammar"].items())
    operands = re.split(grammar["compare"], clause[head.end():].strip(), maxsplit=1, flags=re.I)
    if len(operands) == 2 and not re.search(grammar["comparisonComplete"], operands[1], re.I):
        return "unknown"
    body = operands[0]
    if re.fullmatch(grammar["attributeHead"], head.group(), re.I) and any(
        token.fullmatch(body) for token in _continuation_patterns(fragments, tuple(grammar["identityAttribute"]))
    ):
        body = "record with " + body
    kinds = []
    for operand in re.split(grammar["objects"], body, flags=re.I):
        kind = next((name for name in ("miss", "match", "named", "neutral") if any(
            pattern.fullmatch(operand.strip()) for pattern in _continuation_patterns(fragments, tuple(grammar[name]))
        )), "unknown")
        if kind == "miss" and re.match(grammar["zero"], operand.strip(), re.I):
            kind = "zero"
        if kind == "neutral" and any(p.fullmatch(operand.strip()) for p in _continuation_patterns(
            fragments, ("{{singular}}{{recordKind}}",)
        )) and len(operands) == 1:
            kind = "unlinked_record"
        if kind == "named" and not roles["returnedIdentifier"]:
            kind = "neutral"
        kinds.append(kind)
    if "unknown" in kinds:
        return "unknown"
    if "zero" in kinds:
        if "match" in kinds:
            return "conflict"
        return "unknown" if set(kinds).intersection(("unlinked_record", "neutral")) else "zero"
    if kinds == ["unlinked_record"]:
        return "unlinked_record"
    if "unlinked_record" in kinds:
        return "ambiguous"
    if kinds.count("match") > 1:
        return "multiple_match"
    if "match" in kinds:
        return "mixed_match" if "miss" in kinds else "match"
    if "named" in kinds:
        return "named"
    return "neutral" if "neutral" in kinds else "miss"


def _accounted_read(table, clause, identifiers):
    """Check every operand of the acquisition before allowing its structured outcome."""
    spec = table["confirmation"]["attribution"]
    if _quantified_extent(spec, clause) == "complete":
        return True
    grammar = spec["readOperand"]
    clause = re.sub(grammar["selectedPart"], "", clause, flags=re.I)
    clause = re.sub(grammar["ageResult"], "", clause, flags=re.I)
    clause = re.sub(table["fileMentions"], " sourcevalue ", clause, flags=re.I)
    clause = re.sub(grammar["identifier"], r"\1identityvalue", clause, flags=re.I)
    for pattern in spec["namedInstances"].values():
        for match in reversed(list(re.finditer(pattern, clause, re.I))):
            if _instance_operand(spec, match, clause):
                start, end = match.span(1)
                clause = clause[:start] + "sourcevalue" + clause[end:]
    for value in identifiers:
        if value:
            target = r"(\b(?:for|by|using|with|against)\s+)" + re.escape(value) + r"(?!\w)"
            clause = re.sub(target, r"\1identityvalue", clause, flags=re.I)
    clause = re.sub(r"\bID\s*=\s*(?=\s|$|and\b)", "ID ", clause, flags=re.I)
    clause = re.sub(r"['’]s\b", "", clause, flags=re.I)
    clause = re.sub(grammar["externalProcess"], " process ", clause, flags=re.I)
    parts = re.split(spec["coordinateDetail"], clause, flags=re.I)
    for index, part in enumerate(parts):
        if index and _permitted_continuation(spec, part):
            continue
        words = re.findall(r"[\w-]+|[^\w\s,.:;]", part)
        if not all(re.fullmatch(grammar["word"], word, re.I) for word in words):
            return False
    return True


def _context_statement(table, clause):
    spec = table["confirmation"]["attribution"]
    declaration = re.search(spec["contextDeclaration"], clause, re.I)
    if not declaration:
        return False
    remaining = clause[declaration.end():].strip()
    if not remaining:
        return True
    wrapper = re.search(table["inlineNode"]["wrapperCommand"], clause)
    command = wrapper or re.search(table["inlineNode"]["command"], clause)
    if command:
        return bool(re.fullmatch(table["commandContext"], _command_prefix(table, clause[:command.start()]), re.I))
    remaining = re.sub(table["fileMentions"], " file ", remaining, flags=re.I)
    for pattern in spec["namedInstances"].values():
        for match in reversed(list(re.finditer(pattern, remaining, re.I))):
            if not re.fullmatch(spec["nonInstance"], match.group(1), re.I):
                start, end = match.span(1)
                remaining = remaining[:start] + remaining[end:]
    if re.fullmatch(spec["contextValue"], remaining.strip(), re.I):
        return True
    # An identifier value is data only when the declaration itself labels it as such.
    return (bool(re.search(r"\b(?:marker|ID|identifier)\s+(?:is|was)$", declaration.group(), re.I))
            and bool(re.fullmatch(r"[\w.:-]+" + spec["roleTail"], remaining, re.I)))


def _stage_row_detail(spec, clause, named, previous, current, attempts, original_ids, quoted_values):
    """Refine the previous returned object or describe an additional object of that lookup."""
    stages = spec["rowStages"]
    owners = [attempts[current[kind]] for kind in previous]
    provider = re.fullmatch(stages["providerResult"], clause, re.I)
    exclusive = re.fullmatch(stages["exclusiveResultOwner"], clause, re.I)
    ordinary_provider = (provider and not re.search(stages["definiteObject"], clause, re.I)
                         and not re.search(stages["objectReference"], clause, re.I))
    if named and previous - named and (exclusive or ordinary_provider):
        for kind in previous - named:
            check = attempts[current[kind]]
            if check.latest_object or check.zero_matches:
                check.relocated = True
    if re.fullmatch(stages["delegatedRead"], clause, re.I):
        for check in owners:
            check.foreign_reader_only = True
        return True
    quantified = re.fullmatch(stages["quantifiedMatches"], clause, re.I)
    if quantified and quantified[1].lstrip("0") not in ("", "1"):
        for check in owners:
            check.record_multiple_matches()
        return True
    group = re.fullmatch(stages["groupSize"], clause, re.I)
    if group:
        quantity = group[1].lower()
        size = int(quantity) if quantity.isdigit() else stages["cardinals"][quantity]
        for check in owners:
            if check.group_size is not None or check.latest_object or size < 1:
                check.unresolved_detail = True
            check.group_size = size
        return True
    member = re.fullmatch(stages["memberIdentity"], clause, re.I)
    if member and owners and all(check.group_size is not None for check in owners):
        for check in owners:
            word = member[1].lower()
            index = 2 if word == "other" else max(1, stages["ordinals"].index(word))
            check.classify_member(index, member[2].lower(), last_of_two=word == "other")
        return True
    single = re.fullmatch(stages["singleNamed"], clause, re.I)
    if single and original_ids and len(original_ids) == 1:
        value = quoted_values.get(single[1], single[1])
        for check in owners:
            if check.sole_row_bound and value in check.sole_row_ids:
                continue
            check.sole_row_ids.add(value)
            check.sole_row_bound = True
            matched = value in original_ids
            check.add_object("match" if matched else "miss")
            check.outcome = "matched" if matched else "no-match"
        return True
    definite_single = re.fullmatch(stages["definiteSingleNamed"], clause, re.I)
    if definite_single and original_ids and len(original_ids) == 1 and any(c.sole_row_bound for c in owners):
        value = quoted_values.get(definite_single[1], definite_single[1])
        additive = bool(re.search(spec["returnAdditiveNamed"], clause, re.I))
        for check in owners:
            if check.sole_row_bound and not additive:
                if value not in check.sole_row_ids:
                    check.conflicting_results = True
                    check.sole_row_ids.add(value)
                continue
            matched = value in original_ids
            if matched:
                check.matching_rows += 1
                if check.matching_rows > 1:
                    check.ambiguous = True
                check.outcome = "matched"
            else:
                check.other_objects += 1
                if not check.matching_rows and not check.anonymous_match:
                    check.outcome = "no-match"
        return True
    if re.search(stages["personalGap"], clause, re.I):
        for check in owners:
            check.personal_gap = True
    multiple = re.match(stages["multiplicityHead"], clause, re.I)
    if multiple:
        count = re.search(r"\d+", multiple.group())
        if not count or count.group().lstrip("0") not in ("", "1"):
            identity = clause[multiple.end():]
            original = re.fullmatch(stages["multipleOriginal"], identity, re.I)
            explicit = re.fullmatch(stages["multipleNamed"], identity, re.I)
            value = quoted_values.get(explicit[1], explicit[1]) if explicit else None
            prior = re.fullmatch(stages["priorID"], identity, re.I)
            for check in owners:
                if original or (value and value in original_ids) or (prior and check.latest_object == "match"):
                    check.record_multiple_matches()
                elif (value and original_ids) or (prior and check.latest_object == "miss"):
                    check.other_objects += 2
                else:
                    check.unresolved_detail = True
            return True
    quantity = re.match(stages["quantityQualifier"], clause, re.I)
    if (quantity and quantity[1].lstrip("0") not in ("", "1")
            and re.search(stages["quantifiedResultContext"], clause, re.I)):
        # A stated group may contain only one original. Leave its membership
        # open until the reader accounts for the individual returned records.
        for check in owners:
            if check.group_size is None:
                count = quantity[1].lower()
                check.group_size = (int(count) if count.isdigit() and len(count) < 7
                                    else stages["cardinals"].get(count))
                check.unresolved_population = check.group_size is None
                check.unresolved_detail = True
        return True
    reference = re.match(stages["resultReference"], clause, re.I)
    inverse = re.search(stages["objectReference"], clause, re.I)
    if not inverse and named:
        definite = re.search(stages["definiteObject"], clause, re.I)
        if definite and any(re.search(spec["sources"][kind], clause[:definite.start()], re.I) for kind in named):
            # A source as grammatical subject can identify the prior result without a demonstrative.
            if re.match(stages["sourceSubject"], clause[:definite.start()], re.I):
                inverse = definite
    if (reference or inverse) and named:
        # A back-reference describes the immediately preceding observation. A
        # second source's mention is not a second independent lookup.
        cited = named
        if inverse and inverse.start():
            subject = clause[:inverse.start()]
            cited = {kind for kind in named if re.search(spec["sources"][kind], subject, re.I)} or named
        for kind in previous - cited:
            check = attempts[current[kind]]
            if check.latest_object or check.zero_matches:
                attributed = ((reference and re.match(stages["originPredicate"], clause[reference.end():], re.I))
                              or re.search(stages["sourceOfResult"], clause, re.I))
                if attributed:
                    check.relocated = True
                else:
                    check.uncertain_origin = True
        if previous - cited:
            return False
    equality = next((kind for kind in ("different", "same") if any(
        re.fullmatch(pattern, clause, re.I) for pattern in stages[kind]
    )), None)
    additional = re.fullmatch(stages["additional"], clause, re.I)
    if re.fullmatch(stages["secondaryExcludesOriginal"], clause, re.I):
        for check in owners:
            check.add_object("miss")
        return True
    if not (equality or additional):
        if re.match(stages["secondarySubject"], clause, re.I):
            for check in owners:
                check.unresolved_detail = True
        return False
    applied = False
    for check in owners:
        comparison = ("match" if equality == "same" else "miss") if equality else additional[1].lower()
        if not check.latest_object:
            if additional and comparison in ("original", "different"):
                check.add_object("match" if comparison == "original" else "miss")
                applied = True
            if equality:
                check.pending_relation = comparison
                check.outcome = "matched" if comparison == "match" else "no-match"
                applied = True
            continue
        if additional:
            comparison = {"original": "match", "different": "miss", "same": check.latest_object}[comparison]
            check.add_object(comparison)
        else:
            if check.latest_object in ("match", "miss") and comparison != check.latest_object:
                check.conflicting_results = True
            check.matched_objects -= check.latest_object == "match"
            check.other_objects -= check.latest_object == "miss"
            check.add_object(comparison)
        if comparison in ("match", "miss"):
            check.outcome = "matched" if check.matched_objects else "no-match"
            check.unlinked_record = False
            check.returned_unbound = False
            applied = True
    return applied


_EXHAUSTIVE_NEGATION = re.compile(
    r"\b(?:not|never|did\s+not|didn['’]t|have\s+not|haven['’]t|had\s+not|hadn['’]t|"
    r"without|neither|rather\s+than|instead\s+of)(?:\s+(?:check|checked|search|searched|"
    r"read|scan|scanned|inspect|inspected|query|queried|cover|covered|include|included|"
    r"the|a|an|my|our|that|this|in|of))*\s*$",
    re.I,
)


def _quantified_extent(spec, clause):
    def number(token):
        value = spec["extentNumbers"].get(token.lower())
        if value is not None:
            return value
        # Larger literals may round to the same IEEE-754 value in the browser.
        return float(token) if len(token) <= 15 else None

    portion = re.search(spec["fractionExtent"], clause, re.I)
    percent = re.search(spec["percentExtent"], clause, re.I)
    if portion or percent:
        checked = number((portion or percent).group(1))
        total = number(portion.group(2)) if portion else 100
        if checked is None or total is None:
            return "unknown"
        if checked == 0 and total > 0:
            return "empty"
        if total > 0 and checked == total:
            shape = spec["completeFractionRead"] if portion else spec["completePercentRead"]
            return "complete" if re.fullmatch(shape, clause.strip(), re.I) else "unknown"
        return "partial" if 0 <= checked < total else "invalid"
    return "partial" if re.search(spec["timeExtent"], clause, re.I) else None


def _partial_coverage(spec, clause):
    extent = _quantified_extent(spec, clause)
    if extent:
        return extent in ("empty", "partial")
    return bool(re.fullmatch(spec["detachedPortion"], clause.strip(), re.I)
                or re.search(spec["partialCoverage"], clause, re.I))


def _has_exhaustive_coverage(spec: Dict[str, Any], clause: str) -> bool:
    extent = _quantified_extent(spec, clause)
    if extent:
        return extent == "complete"
    if re.search(spec["sampledCoverage"], clause, re.I):
        return False
    for match in re.finditer(spec["exhaustiveCoverage"], clause, re.I):
        if not _EXHAUSTIVE_NEGATION.search(clause[:match.start()]):
            return True
    return False


def _scope_constraints(table, reports, quoted_values, source, result, source_instances):
    """Keep explicit restrictions on the reported lookup independent of result order."""
    spec = table["confirmation"]["attribution"]
    active = {source}
    restrictions = {}
    subsequent = set()
    sourceless_partial = False
    saw_named_lookup = False
    unconsumed_reads = set()
    denied_instances = set()
    last_named: Set[str] = set()
    unverified_extent = False
    sourceless_inconsistent = False
    stages = spec["rowStages"]
    for clauses in reports:
        for raw in clauses:
            roles, clause = _report_roles(spec, raw, quoted_values)
            clause = clause.strip()
            named = {kind for kind, pattern in spec["sources"].items() if re.search(pattern, clause, re.I)}
            inspected = _source_instances(table, clause, quoted_values)[source]
            contrary = (re.search(spec["scopeReadNegative"], clause, re.I)
                        or re.search(spec["alternateLookupTarget"], clause, re.I))
            # An unintroduced bare token following "store" can be a qualification,
            # rather than a distinct object. Only displace a denial with an explicit name.
            labeled = source == "jsonl" or re.search(r"\b(?:named|called)\s+|\bquoted:", clause, re.I)
            if source_instances and inspected and source_instances.isdisjoint(inspected) and (not contrary or labeled):
                continue
            corrected = re.search(spec["correctedInspection"], clause, re.I)
            performed = re.search(spec["lookupPerformed"], clause, re.I)
            extent = _quantified_extent(spec, clause)
            exhaustive = _has_exhaustive_coverage(spec, clause)
            # A quantified population can still carry a limiting complement.
            # Only a source locator and the lookup target preserve its full scope.
            if exhaustive and extent != "complete" and performed and re.search(spec["populationRead"], clause, re.I):
                exhaustive = any(
                    not _EXHAUSTIVE_NEGATION.search(clause[:match.start()])
                    and re.fullmatch(spec["coverageAcquisitionTail"], clause[match.end():], re.I)
                    for match in re.finditer(spec["exhaustiveCoverage"], clause, re.I)
                )
            if named:
                last_named = named
            source_reopen = last_named == {source} and re.fullmatch(spec["sourceReopen"], clause, re.I)
            if performed and not named and not saw_named_lookup and not exhaustive and not source_reopen:
                # A detached acquisition has no established population. A later
                # named query can certify its extent only by explicitly covering it.
                unverified_extent = True
            if named and performed:
                saw_named_lookup = True
                for kind in named:
                    prior = restrictions.setdefault(kind, set())
                    if kind in unconsumed_reads:
                        prior.add("confirmation_unresolved_lookup")
                    if exhaustive:
                        prior.difference_update(("confirmation_partial", "confirmation_unresolved_lookup"))
                        if kind == source:
                            sourceless_partial = False
                            unverified_extent = False
                    if (re.search(spec["ledger"]["subsequentPersonalRead"], clause, re.I)
                            or (kind == source and inspected and inspected == denied_instances
                                and re.search(spec["scopeReadLead"], clause, re.I)
                                and re.search(spec["lookupTargetRole"], clause, re.I))):
                        subsequent.add(kind)
                    if corrected and re.search(spec["original"], clause, re.I):
                        prior.difference_update(("confirmation_other_source", "confirmation_other_file"))
            elif not named and _has_exhaustive_coverage(spec, clause):
                sourceless_partial = False
            completed = (_returned_result(spec, clause, roles) in ("match", "miss", "zero", "mixed_match")
                         or re.search(spec["personalBoundReturn"], clause, re.I)
                         or re.fullmatch(spec["ledger"]["completedReturn"], clause, re.I))
            if completed:
                for kind in subsequent & (named or active):
                    restrictions[kind].discard("confirmation_unchecked")
                    subsequent.discard(kind)
            provider = re.fullmatch(stages["providerResult"], clause, re.I)
            if (re.fullmatch(stages["exclusiveResultOwner"], clause, re.I)
                    or (provider and re.search(spec["ledger"]["exclusiveProvider"], clause, re.I))):
                for kind in set(spec["sources"]) - named:
                    restrictions.setdefault(kind, set()).add("confirmation_other_source")
                continue
            reference = re.match(stages["resultReference"], clause, re.I)
            attributed = (named and not corrected and (
                (reference and re.match(stages["originPredicate"], clause[reference.end():], re.I))
                or re.search(stages["sourceOfResult"], clause, re.I)
            ))
            if attributed and not re.search(spec["lookupPerformed"], clause, re.I):
                for kind in set(spec["sources"]) - named:
                    restrictions.setdefault(kind, set()).add("confirmation_other_source")
                continue
            # Scope modifiers on an earlier acquisition must be consumed before a
            # repeated lookup can receive a structured source-wide conclusion.
            if named and performed:
                unconsumed_reads.difference_update(named)
                if ((source == "jsonl" or result == "no-match") and re.search(spec["scopeReadLead"], clause, re.I)
                        and not exhaustive
                        and not re.search(spec["reportHasOutcome"], clause, re.I)
                        and not re.fullmatch(spec["simpleScopeRead"], clause, re.I)
                        and not _permitted_continuation(spec, clause)):
                    unconsumed_reads.update(named)
            reason = None
            if extent == "invalid" or (extent == "empty" and result == "matched"):
                reason = "confirmation_inconsistent"
            elif extent == "unknown":
                reason = "confirmation_unresolved_lookup"
            elif re.fullmatch(spec["ledger"]["differentInstance"], clause, re.I):
                reason = "confirmation_other_file" if source == "jsonl" else "confirmation_other_source"
            elif (re.fullmatch(stages["delegatedRead"], clause, re.I)
                  or re.fullmatch(spec["ledger"]["exclusiveReader"], clause, re.I)):
                reason = "confirmation_unchecked"
            elif (re.fullmatch(spec["ledger"]["deniedSource"], clause, re.I)
                  or re.fullmatch(spec["ledger"]["uninspectedSource"], clause, re.I)):
                reason = "confirmation_unchecked"
            elif re.fullmatch(spec["ledger"]["deniedIdentity"], clause, re.I):
                reason = "confirmation_inconsistent"
            elif named and re.search(spec["scopeReadNegative"], clause, re.I):
                denied_instances.update(inspected)
                reason = "confirmation_unchecked"
            elif named and performed and re.search(spec["alternateLookupTarget"], clause, re.I):
                reason = "confirmation_other_run"
            elif (result == "no-match" or source == "jsonl") and (
                re.search(spec["sampledCoverage"], clause, re.I)
                or (result == "no-match" and re.search(spec["finiteRead"], clause, re.I) and not exhaustive)
                or re.fullmatch(spec["ledger"]["partialExtent"], clause, re.I)
                or (_partial_coverage(spec, clause)
                    and not _has_exhaustive_coverage(spec, clause))
            ):
                reason = "confirmation_partial"
            elif result == "no-match" and re.search(spec["populationRead"], clause, re.I) and not exhaustive:
                reason = "confirmation_unresolved_lookup"
            if reason:
                if not (named or active):
                    if reason == "confirmation_partial":
                        sourceless_partial = True
                    elif reason == "confirmation_inconsistent":
                        sourceless_inconsistent = True
                for kind in named or active:
                    restrictions.setdefault(kind, set()).add(reason)
                    subsequent.discard(kind)
            elif named and re.search(spec["lookupPerformed"], clause, re.I):
                active = named
    if sourceless_partial and (result == "no-match" or source == "jsonl"):
        restrictions.setdefault(source, set()).add("confirmation_partial")
    if sourceless_inconsistent:
        restrictions.setdefault(source, set()).add("confirmation_inconsistent")
    if unverified_extent and (result == "no-match" or source == "jsonl" and result == "matched"):
        restrictions.setdefault(source, set()).add("confirmation_unresolved_lookup")
    priority = ("confirmation_other_run", "confirmation_other_source", "confirmation_other_file",
                "confirmation_unchecked", "confirmation_inconsistent", "confirmation_partial",
                "confirmation_unresolved_lookup")
    return next((reason for reason in priority if reason in restrictions.get(source, ())), None)


def _filewide_match_coverage(table, reports, quoted_values, source_instances, original_ids):
    """Require a firsthand full-file ID search followed by its own matching-row report."""
    spec = table["confirmation"]["attribution"]
    clauses = [clause.strip() for turn in reports for clause in turn if clause.strip()]
    while clauses and re.fullmatch(spec["filewideNeutralTail"], clauses[-1], re.I):
        clauses.pop()
    if not clauses:
        return False, False
    last = clauses.pop()
    if re.fullmatch(spec["filewideResult"], last, re.I) and clauses:
        last = clauses.pop()
    elif not re.search(r"\band\s+(?:found|got|saw|observed)\s+", last, re.I):
        return False, False
    roles, scope = _report_roles(spec, last, quoted_values)
    if not re.fullmatch(spec["filewideSearch"], scope.strip(), re.I):
        return False, False
    files = _report_files(table, last, quoted_values)
    if source_instances and files != source_instances:
        return False, False
    target_ids = set(roles["lookupIdentifier"])
    original_target = (len(target_ids) == 1 and target_ids == original_ids if target_ids
                       else bool(re.search(r"\boriginal\s+(?:decision\s+)?ID\b", scope, re.I)))
    if not original_target:
        return False, False
    # Only discharge an unparsed narrative when every preceding statement describes
    # an earlier limited inspection of this same file. Other qualifications stand.
    limited_history = all(
        (re.fullmatch(spec["earlierLimitedFileSearch"], clause, re.I)
         or re.fullmatch(spec["detachedPortion"], clause, re.I))
        and _report_files(table, clause, quoted_values).issubset(files)
        for clause in clauses
    )
    return True, limited_history


def _confirmation_conflict(table, source, result, turns, action, facts, guide_origin, eligible,
                           summary_out: Optional[Dict[str, Any]] = None):
    """Bind an observation to its source and target before interpreting a structured outcome."""
    spec = table["confirmation"]["attribution"]
    active: Set[str] = set()
    mentioned: Set[str] = set()
    original_marker = False
    disowned_report = set()
    launch_files = guide_origin.files
    destinations: Dict[str, Set[str]] = {name: set() for name in spec["sources"]}
    destinations["jsonl"].update(launch_files)
    destinations["receiver"].update(guide_origin.receivers)
    reports, quoted_values = _report_clauses(table, turns)
    original_ids, shared_ids, shared_unspecified = _report_identities(table, reports, quoted_values)
    if guide_origin.identifier:
        original_ids = {guide_origin.identifier}
    for clauses in reports:
        for clause in clauses:
            _, scope = _report_roles(spec, clause, quoted_values)
            if (not launch_files and re.search(spec["fileContext"], scope, re.I)
                    and not re.search(spec["lookupPerformed"], scope, re.I)):
                destinations["jsonl"].update(_report_files(table, scope, quoted_values))
            if re.search(spec["instanceContext"], scope, re.I) and not re.search(spec["lookupPerformed"], scope, re.I):
                for name, values in _source_instances(table, scope, quoted_values).items():
                    if name != "jsonl":
                        destinations[name].update(values)
    # A continuation belongs to the preceding lookup of that source. A different source
    # instance or identifier starts a separate attempt and cannot replace the original one.
    unique_ids = original_ids - shared_ids
    origin = {name: (name, frozenset(instances), frozenset(unique_ids)) for name, instances in destinations.items()}
    attempts = {key: _SourceCheck() for key in origin.values()}
    current = dict(origin)
    latest = dict(origin)
    foreign_context: Set[str] = set()
    unbound_details = []
    unresolved_stages: Set[str] = set()
    inspected_sources: Set[str] = set()
    firsthand_reads = set()
    language = table["lookupLanguage"]
    questions = _continuation_patterns(tuple(language["fragments"].items()),
                                       tuple(row["pattern"] for row in language["productions"]
                                             if row["facts"] == ["question"]))
    background_sources = set()
    narrative_gap = any(re.fullmatch(spec["narrativeGap"], clause, re.I)
                        for clauses in reports for clause in clauses)
    if "readDifferentPath" in facts:
        attempts[origin["jsonl"]].correct_instance = False
    episodes = [_lookup_episode(table, clauses) for clauses in reports]
    for turn_index, clauses in enumerate(episodes):
        if turn_index and not active and action in ("query_storage", "stored") and source == "storage":
            active = {source}
        for clause in clauses:
            if (turn_index and re.fullmatch(spec["clarifySourceSelection"], clause.strip(), re.I)
                    and _report_files(table, clause, quoted_values) == destinations["jsonl"]):
                continue
            if re.fullmatch(table["lookupLanguage"]["phraseRoles"]["unreadDownstream"], clause.strip(), re.I):
                attempts[origin["storage"]].unchecked = True
                continue
            if (re.fullmatch(language["phraseRoles"]["neutralReadQuestion"], clause.strip(), re.I)
                    or any(pattern.fullmatch(clause.strip()) for pattern in questions)):
                continue
            if re.fullmatch(spec["reportIntent"], clause, re.I):
                continue
            if re.fullmatch(spec["narrativeGap"], clause, re.I):
                continue
            roles, source_scope = _report_roles(spec, clause, quoted_values)
            source_scope = re.sub(spec["rowStages"]["completedAspect"], r"\1", source_scope.strip(), flags=re.I)
            # The writer's output and a retained ID describe the evidence used for
            # a lookup. Neither assertion reports that the reader inspected a row.
            background = spec["backgroundRoles"]
            if (re.match(table["intentPolicy"]["artifactSyntax"]["inventoryLead"], clause.strip(), re.I)
                    and not _local_task_context(table, clause).strip()):
                continue
            file_scope = re.sub(table["fileMentions"], " sourcefile ", clause, flags=re.I)
            if re.fullmatch(spec["rowStages"]["writerInput"], clause.strip(), re.I):
                continue
            if re.fullmatch(background["writer"], file_scope, re.I):
                background_sources.add("jsonl")
                continue
            retained = re.fullmatch(background["identifier"], clause, re.I)
            if retained and quoted_values.get(retained.group(1), retained.group(1)) in unique_ids:
                continue
            if re.fullmatch(background["rowQuestion"], clause, re.I):
                continue
            if background_sources and not inspected_sources and not active and source_scope.strip():
                active = set(background_sources)
            verbs = re.sub(table["fileMentions"], lambda match: " " * len(match.group()), source_scope, flags=re.I)
            checked = re.search(spec["lookupPerformed"], verbs, re.I)
            if active and re.match(spec["resultContinuation"], source_scope, re.I):
                checked = None
            denied_check = (re.search(spec["unchecked"], source_scope, re.I)
                            or re.search(spec["unseenResult"], source_scope, re.I))
            reported = checked or re.search(spec["resultActor"], source_scope, re.I)
            other_reader = _other_reader(spec, source_scope, reported)
            original = bool(re.search(spec["original"], source_scope, re.I))
            qualified = not re.search(spec["uncertain"], source_scope, re.I)
            if re.search(spec["originalMarker"], source_scope, re.I) and qualified:
                original_marker = True
            named = {key for key, pattern in spec["sources"].items() if re.search(pattern, source_scope, re.I)}
            if (checked or denied_check) and re.search(spec["fileReference"], source_scope, re.I):
                named.add("jsonl")
            if _stage_row_detail(spec, source_scope.strip(), named, active or {source}, current, attempts,
                                 unique_ids, quoted_values):
                continue
            details = {role for role, pattern in spec["detailRoles"].items() if re.search(pattern, source_scope, re.I)}
            if (details or re.search(spec["standaloneResult"], source_scope, re.I)) and not (named or active):
                # A standalone result qualifier still constrains the submitted report.
                active = {source}
            meaning = {name for name, rule in spec["observedSemantics"].items() if _matches(rule, source_scope)}
            if (re.match(spec["rowStages"]["unknownResult"], source_scope, re.I)
                    and not _context_statement(table, clause)):
                returned = _returned_result(spec, source_scope.strip(), roles)
                allowed_read = checked and _accounted_read(table, source_scope, roles["lookupIdentifier"])
                consumed = returned or allowed_read or _permitted_continuation(spec, source_scope)
                if returned == "unknown" or not consumed:
                    unresolved_stages.update(named or active or {source})
            if "exclusiveEvidence" in meaning and active:
                for target in active:
                    if "externalEvidence" in meaning or (named and target not in named):
                        attempts[current[target]].foreign_reader_only = True
            exclusive_subject = re.match(spec["exclusiveSubject"], source_scope, re.I)
            if exclusive_subject and named and not other_reader:
                for other in set(origin) - named:
                    attempts[origin[other]].unchecked = True
            if re.fullmatch(spec["exclusiveReference"], source_scope, re.I):
                for other in set(origin) - (mentioned or active):
                    attempts[origin[other]].unchecked = True
            if other_reader:
                foreign_context = named or active or set(origin)
                delegated = bool(re.search(
                    r"\b(?:on\s+(?:my|our)\s+behalf|for\s+(?:me|us)|instead\s+of\s+(?:me|us))\b",
                    source_scope.strip(), re.I,
                ))
                for target in foreign_context:
                    prior = attempts[origin[target]]
                    if not prior.outcome and re.search(spec["foreignLookup"], source_scope, re.I):
                        prior.foreign_target = True
                    if re.search(spec["rowStages"]["remainingPortion"], source_scope, re.I):
                        prior.personal_gap = True
                    prior.clarification_veto = True
                    excluded_reader = re.search(spec["readerExcluded"], source_scope, re.I)
                    if (exclusive_subject or excluded_reader or delegated or not prior.original_target
                            or (not prior.outcome and (not checked or not narrative_gap))):
                        prior.foreign_reader_only = True
                continue
            # Once a source is under inspection, a follow-on statement about it
            # must be accounted for, even when it contains no familiar outcome term.
            bound_before = bool(active)
            if checked or re.search(spec["detailSelf"], source_scope, re.I):
                foreign_context = set()
            elif foreign_context and (not named or named <= foreign_context):
                continue
            clause = source_scope
            inspected = _source_instances(table, source_scope, quoted_values)
            sought = set(roles["lookupIdentifier"])
            if checked and not sought:
                alternatives = re.search(spec["lookupAlternatives"], clause[checked.end():], re.I)
                operand = alternatives or re.search(spec["bareQueryTarget"], clause[checked.end():], re.I)
                if operand and (alternatives or original_ids):
                    value = operand.group(1)
                    if not re.fullmatch(spec["genericQueryTarget"], value, re.I):
                        sought.add(quoted_values.get(value, value))
            subject = re.search(spec["outcomeTarget"], clause, re.I)
            if subject:
                sought = {quoted_values.get(subject.group(1), subject.group(1))}
            if named:
                mentioned = named
            unbound_source = False
            if checked and not (named or active):
                candidates = {kind for kind, instances in destinations.items() if instances}
                if not candidates and re.search(spec["sourceReference"], clause, re.I):
                    candidates = mentioned
                if len(candidates) == 1:
                    active = candidates
                else:
                    unbound_source = True
            event = dict(current)
            for name in named or active:
                if checked or subject or re.search(spec["attempted"], clause, re.I):
                    instance = frozenset(inspected[name] or (current[name][1] if subject else destinations[name]))
                    identifiers = frozenset(sought or unique_ids or original_ids)
                    event[name] = (name, instance, identifiers)
                    attempts.setdefault(event[name], _SourceCheck())
                    if checked or not subject:
                        current[name] = event[name]
                latest[name] = event[name]
            checks = {name: attempts[key] for name, key in event.items()}
            if sought and re.search(spec["receiptBindsTarget"], source_scope, re.I) and (
                not original_ids or sought == original_ids
            ):
                original = True
            inquiry = (re.search(spec["questionLead"], source_scope, re.I)
                       and all(re.fullmatch(spec["neutralQuestionWords"], word, re.I)
                               for word in re.findall(r"[\w-]+", source_scope)))
            known_ids = original_ids | set(roles["lookupIdentifier"])
            unbound_read = unbound_source and not _accounted_read(table, source_scope, known_ids)
            if not inspected_sources and not active and source_scope.strip() and (not checked or unbound_read):
                if not (inquiry or roles["declaredIdentifier"] or _context_statement(table, clause)
                        or _permitted_continuation(spec, clause)):
                    unbound_details.append((named, clause))
            if checked and named and not bound_before:
                if not _accounted_read(table, source_scope, known_ids):
                    unbound_details.append((named, source_scope))
                linked = re.split(spec["coordinateDetail"], source_scope, flags=re.I)[1:]
                target_anchor = re.search(spec["lookupSuffixAnchor"], source_scope[checked.end():], re.I)
                trailing = source_scope[checked.end() + target_anchor.end():].strip(" ,") if target_anchor else ""
                tail_parts = re.split(spec["coordinateDetail"], trailing, maxsplit=1, flags=re.I)
                if len(tail_parts) == 2 and re.fullmatch(spec["neutralLookupTail"], tail_parts[0], re.I):
                    trailing = tail_parts[1]
                if trailing and not re.fullmatch(spec["neutralLookupTail"], trailing, re.I):
                    detail = re.sub(r"^(?:and|then)\s+", "", trailing, flags=re.I)
                    if not _permitted_continuation(spec, detail):
                        linked.append(detail)
                if any(not kinds or kinds & named for kinds, _ in unbound_details) or (linked and not all(
                    _permitted_continuation(spec, phrase)
                    or (named == {"jsonl"} and re.fullmatch(spec["fileListOperand"], phrase.strip(), re.I))
                    for phrase in linked
                )):
                    for name in named:
                        checks[name].unaccounted = True
                        checks[name].clarification_veto = True
                unbound_details.clear()
            if (bound_before and source_scope.strip() and not inquiry
                    and not roles["declaredIdentifier"]):
                for name in named or active:
                    permitted = (_permitted_continuation(spec, source_scope)
                                 or re.fullmatch(spec["completeFileRead"], source_scope, re.I)
                                 or re.fullmatch(spec["ledger"]["uninspectedSource"], source_scope.strip(), re.I))
                    if not permitted:
                        checks[name].unaccounted = True
                        checks[name].clarification_veto = True
                    if re.search(spec["outsideInstance"], source_scope, re.I):
                        checks[name].correct_instance = False
            # A recognized noun phrase alone cannot certify a record. Index
            # the actual object, identity and multiplicity on the owning lookup.
            owners = ((named or active) & inspected_sources) | (named if checked else set())
            if not owners and re.match(spec["standaloneResult"], source_scope, re.I):
                owners = named or active or {source}
            result_grammar = spec["resultOperand"]
            reported_sources = named or active
            if (reported_sources and source not in reported_sources
                    and (roles["returnedIdentifier"] or re.match(result_grammar["head"], source_scope, re.I))):
                attempts[origin[source]].clarification_veto = True
            mixed_match = False
            for result_clause in re.split(result_grammar["combinedRead"], source_scope, flags=re.I) if owners else ():
                if re.match(result_grammar["implicitReader"], result_clause, re.I):
                    result_clause = "it " + result_clause.lstrip()
                returned = _returned_result(spec, result_clause, roles)
                if returned == "mixed_match":
                    mixed_match = True
                    returned = "match"
                if not returned:
                    continue
                parsed = returned
                for name in owners:
                    check = checks[name]
                    returned = parsed
                    if returned in ("match", "miss", "unlinked_record"):
                        check.add_object(returned)
                        returned = check.latest_object
                    if returned == "named":
                        returned_ids = roles["returnedIdentifier"]
                        if returned_ids and len(unique_ids) == 1:
                            check.latest_object = "match" if returned_ids[-1] in unique_ids else "miss"
                    if (returned in ("match", "miss", "named", "zero", "unlinked_record") and check.original_target
                            and re.match(spec["rowStages"]["completedReturn"], result_clause.strip(), re.I)):
                        check.pending = False
                    if returned in ("match", "named", "miss", "zero", "unlinked_record"):
                        for other in set(origin) - owners:
                            attempts[origin[other]].clarification_veto = True
                    if returned == "conflict":
                        check.conflicting_results = True
                    if returned == "zero":
                        check.latest_object = "zero"
                        check.zero_matches = True
                        check.conflicting_results |= (check.anonymous_match or check.matching_rows > 0
                                                      or bool(original_ids.intersection(roles["returnedIdentifier"])))
                    if returned == "match":
                        check.conflicting_results |= check.zero_matches
                        check.anonymous_match = True
                    if (returned == "named" and check.outcome == "matched"
                            and re.search(spec["returnAdditiveNamed"], result_clause, re.I)
                            and original_ids.intersection(roles["returnedIdentifier"])):
                        check.ambiguous = True
                    if returned == "multiple_match":
                        check.record_multiple_matches()
                    elif returned == "ambiguous":
                        check.ambiguous = True
                    elif returned == "unknown":
                        check.unaccounted = True
                        check.clarification_veto = True
                    elif returned in ("neutral", "unlinked_record"):
                        check.unlinked_record = returned == "unlinked_record"
                        check.returned_unbound = True
                    elif returned in ("match", "miss", "zero"):
                        if returned == "match" and check.outcome == "matched" and re.match(
                            spec["additionalResult"], result_clause, re.I
                        ):
                            check.ambiguous = True
                        check.outcome = "matched" if returned == "match" else "no-match"
                        check.returned_unbound = False
                    if returned in ("miss", "zero"):
                        meaning.add("differentTarget")
            if re.search(spec["resultOperand"]["comparisonComplete"], source_scope, re.I):
                for name in named or active:
                    checks[name].returned_unbound = False
            if checked:
                inspected_sources.update(named)
            if unbound_source:
                for kind in origin:
                    attempts[origin[kind]].unresolved_lookup = True
            for name in named or active:
                if checked and sought:
                    checks[name].unresolved_lookup = not original and not bool(original_ids)
                elif checked and original:
                    checks[name].unresolved_lookup = False
                wanted = destinations[name]
                different_instance = inspected[name] and wanted and inspected[name].isdisjoint(wanted)
                if checked and different_instance:
                    checks[name].correct_instance = False
                if shared_ids.intersection(event[name][2]) or (shared_unspecified and not unique_ids):
                    checks[name].shared_identifier = True
            failed = (re.search(spec["attempted"], clause, re.I) or re.search(spec["readFailed"], clause, re.I)
                      or re.search(spec["readException"], clause) or re.search(spec["plannedRead"], clause, re.I))
            excluded_source = checked and re.search(spec["excludedOriginalSource"], clause[checked.end():], re.I)
            uncertain_source = not excluded_source and re.search(spec["unclearSource"], clause, re.I)
            uncertain_read = checked and (not qualified or uncertain_source
                                          or re.search(spec["unclearTarget"], clause, re.I))
            if uncertain_read and not named and not active:
                for possible in origin:
                    attempts[origin[possible]].unchecked = True
            if failed or uncertain_read or denied_check:
                blocked = named or active
                if not re.fullmatch(table["lookupLanguage"]["phraseRoles"]["inactiveInspection"],
                                    source_scope.strip(), re.I):
                    active = set(blocked)
                for target in blocked:
                    wanted = destinations[target]
                    if inspected[target] and wanted and inspected[target].isdisjoint(wanted):
                        continue
                    checks[target].unchecked = True
                    checks[target].original_target = False
                    checks[target].outcome = None
                continue
            if checked and qualified:
                for target in named:
                    if re.search(spec["firstPersonActor"], source_scope[:checked.start()], re.I):
                        firsthand_reads.add(current[target])
                    else:
                        firsthand_reads.discard(current[target])
                    if re.search(spec["sourceByReference"], clause, re.I) and re.search(
                        spec["lookupTargetRole"], clause, re.I
                    ):
                        checks[target].referenced_check = True
                    if _partial_coverage(spec, clause):
                        checks[target].partial = True
                    elif _has_exhaustive_coverage(spec, clause):
                        checks[target].partial = False
                    if (checks[target].group_size is None and shared_ids and sought and set(sought) == unique_ids
                            and re.search(spec["personalBoundReturn"], clause, re.I)):
                        checks[target].unresolved_detail = False
                    corrected = re.search(spec["correctedInspection"], clause, re.I)
                    if inspected[target] and destinations[target] and corrected:
                        attempts[origin[target]].correct_instance = inspected[target] == destinations[target]
                    if excluded_source:
                        checks[target].correct_instance = False
                    elif ((checks[target].correct_instance is not False or corrected)
                          and inspected[target] and destinations[target]):
                        checks[target].correct_instance = (inspected[target] == destinations[target]
                                                           and len(inspected[target]) == 1)
                    elif (checks[target].correct_instance is not False
                          and re.search(spec["originalSource"], clause, re.I)):
                        checks[target].correct_instance = True
            # A search and its result can occupy separate sentences. Apply the
            # qualification to that lookup, without starting another source check.
            for target in named or active:
                check = checks[target]
                if "failedSearch" in meaning or re.search(spec["detailPending"], clause, re.I):
                    check.pending = True
                elif (check.original_target and qualified and (re.search(spec["sameReaderResult"], clause, re.I)
                      or re.fullmatch(spec["completedStatus"], clause, re.I))):
                    check.pending = False
                    if re.search(spec["sameReaderResult"], clause, re.I):
                        check.foreign_reader_only = False
                if (re.search(spec["returnedIdentitySubject"], clause, re.I)
                        and re.search(spec["foreign"], clause, re.I)):
                    check.outcome = "no-match"
                if "limitedSearch" in meaning or _partial_coverage(spec, clause):
                    check.partial = True
                if re.search(spec["returnedObject"], clause, re.I) and re.search(spec["unclearTarget"], clause, re.I):
                    check.unresolved_lookup = True
                different = "differentTarget" in meaning or re.search(spec["identifierComparison"], clause, re.I)
                if not mixed_match and different:
                    check.outcome = "no-match"
                elif qualified and re.search(spec["equalIdentifiers"], clause, re.I):
                    check.outcome = "matched"
            # Structured fields may supply an unreported result. If the reader
            # describes one, interpret that detail on the same observation. An
            # unrecognized qualifier cannot authorize a stronger claim.
            for target in (named or active) if details else ():
                check = checks[target]
                if "comparison" in details:
                    if not mixed_match and re.search(spec["detailMismatch"], clause, re.I):
                        check.outcome = "no-match"
                    elif not (re.search(spec["equalIdentifiers"], clause, re.I)
                              or re.search(spec["exclusiveOther"], clause, re.I)):
                        check.unresolved_detail = True
                if "assessment" in details and not details.intersection(("comparison", "progress", "identity")):
                    understood = (roles["returnedIdentifier"] or any(re.search(spec[name], clause, re.I) for name in
                                  ("match", "miss", "originalMatch", "equalIdentifiers", "identifierComparison",
                                   "detailAffirmativeIdentity", "detailNeutral", "detailComplete")))
                    if not understood:
                        check.unresolved_detail = True
                if "identity" in details:
                    identified = (roles["returnedIdentifier"]
                                  or re.search(spec["detailAffirmativeIdentity"], clause, re.I))
                    if re.search(spec["detailNoID"], clause, re.I) or not identified:
                        check.unresolved_detail = True
                if "source" in details and (re.search(spec["excludedOriginalSource"], clause, re.I)
                                            or not re.search(spec["detailOriginalSource"], clause, re.I)):
                    check.correct_instance = False
                if "progress" in details:
                    if re.search(spec["detailLimited"], clause, re.I):
                        check.partial = True
                    elif not check.pending and not re.search(spec["detailComplete"], clause, re.I):
                        check.unchecked = True
            if checked and qualified and named:
                positions = [m.start() for key in named for m in [re.search(spec["sources"][key], source_scope, re.I)]
                             if m is not None]
                if not positions:
                    positions.append(checked.end())
                first = min(positions)
                if "jsonl" in named:
                    filename = re.search(table["fileMentions"], source_scope, re.I)
                    if filename:
                        first = min(first, filename.start())
                gap = clause[checked.end():first]
                before = re.search(spec["exclusivePrefix"], clause[:checked.start()], re.I)
                if ((before and re.fullmatch(spec["exclusiveGap"], gap, re.I))
                        or re.fullmatch(spec["exclusiveSuffix"], gap, re.I)):
                    for target in checks.keys() - named:
                        attempts[origin[target]].unchecked = True
            if named and (checked or re.search(spec["observation"], verbs, re.I)):
                active = named
            targets = named or active or set(spec["sources"])
            if not named and re.search(spec["runlessReport"], clause, re.I):
                targets = set(spec["sources"])
            if checked and qualified and (named or re.search(spec["reportRef"], clause, re.I)):
                for target in targets:
                    checks[target].unchecked = False
                    if re.search(spec["ledger"]["subsequentPersonalRead"], clause, re.I):
                        checks[target].foreign_reader_only = False
            attribution = re.sub(spec["readerContext"], "", source_scope, flags=re.I)
            attribution = re.sub(spec["notForeign"], "", attribution, flags=re.I)
            foreign = bool(re.search(spec["foreign"], attribution, re.I))
            explicit = bool(re.search(spec["reportedForeign"], clause, re.I)
                            or re.search(spec["foreignLookup"], clause, re.I))
            query_ids = set(sought)
            if subject:
                query_ids.add(quoted_values.get(subject.group(1), subject.group(1)))
            row_ids = set(roles["returnedIdentifier"])
            comparable = original_ids and query_ids
            if comparable and (unique_ids or original_ids) != query_ids and not shared_ids.intersection(query_ids):
                foreign, explicit = True, True
            original_target = original or original_marker or (comparable and (unique_ids or original_ids) == query_ids)
            if checked and qualified and original_target and not (foreign and explicit):
                for target in targets:
                    checks[target].original_target = True
            ambiguous_rows = re.search(spec["ambiguousRows"], clause, re.I)
            miss = not mixed_match and ("differentTarget" in meaning or re.search(spec["miss"], clause, re.I))
            if not (checked or ambiguous_rows or miss or re.search(spec["observation"], clause, re.I)
                    or re.search(spec["exclusiveOther"], clause, re.I)):
                continue
            for target in targets:
                check = checks[target]
                # Foreign rows can be returned by a search for the original identifier.
                contents = check.original_target and (re.search(spec["returnedContents"], clause, re.I)
                                                      or re.search(spec["reportedContents"], clause, re.I))
                if foreign and (explicit or not contents):
                    if re.search(spec["reportedForeign"], clause, re.I):
                        disowned_report.add(target)
                    check.foreign_target = True
                    check.original_target = False
                    check.outcome = None
                    continue
                same_id = query_ids and (unique_ids or original_ids) == query_ids
                identified = original or same_id
                correction = (qualified and identified and (named or re.search(spec["reportRef"], clause, re.I))
                              and (checked or re.search(spec["identifiesOriginal"], clause, re.I)))
                if correction:
                    disowned_report.discard(target)
                    check.foreign_target = False
                    check.original_target = True
                if ambiguous_rows or (original_ids and len(unique_ids or original_ids) != 1 and (query_ids or row_ids)):
                    check.ambiguous = True
                if not check.foreign_target and (check.original_target or (row_ids and original_ids)):
                    if miss:
                        check.outcome = "no-match"
                    elif qualified and len(unique_ids or original_ids) == 1 and row_ids:
                        additive = (bool(re.search(spec["returnAdditiveNamed"], clause, re.I))
                                    or bool(re.match(spec["additionalResult"], clause, re.I)))
                        if check.sole_row_bound and not additive:
                            if row_ids - check.sole_row_ids:
                                check.conflicting_results = True
                                check.sole_row_ids.update(row_ids)
                            continue
                        if (not additive and not ambiguous_rows and len(row_ids) == 1
                                and len(roles["returnedIdentifier"]) == 1
                                and not check.matching_rows and not check.other_objects and not check.zero_matches):
                            check.sole_row_ids.update(row_ids)
                            check.sole_row_bound = True
                        count = sum(value in (unique_ids or original_ids) for value in roles["returnedIdentifier"])
                        check.matching_rows += count
                        if check.matching_rows > 1:
                            check.ambiguous = True
                        check.conflicting_results |= check.zero_matches and check.matching_rows > 0
                        check.outcome = "matched" if check.matching_rows or check.anonymous_match else "no-match"
                    elif qualified and re.search(spec["originalMatch"], clause, re.I):
                        check.outcome = "matched"
                    elif re.search(spec["exclusiveOther"], clause, re.I):
                        check.outcome = "no-match"
                    elif qualified and not foreign and re.search(spec["match"], clause, re.I):
                        check.outcome = "matched"
    if source in disowned_report:
        return "confirmation_other_run"
    original_check = attempts[origin[source]]
    last_check = attempts[latest[source]]
    selected_key = origin[source] if original_check.outcome or original_check.ambiguous else latest[source]
    if (source == "jsonl" and not last_check.outcome and not original_check.outcome
            and not original_check.ambiguous and not origin[source][1] and latest[source][1]):
        completed_files = [key for key, item in attempts.items() if key[0] == source and key[1]
                           and item.original_target and item.outcome == result]
        if len(completed_files) == 1 and completed_files[0][1].isdisjoint(latest[source][1]):
            selected_key = completed_files[0]
    check = attempts[selected_key]
    if source == "storage" and "foreignStoreComparison" in facts:
        return "confirmation_other_run"
    if source == "storage" and check.outcome is None:
        if "linkedStoreReadback" in facts:
            check.outcome = "matched"
        elif "storageIDMismatch" in facts:
            check.outcome = "no-match"
    filewide_match, complete_account = (False, False)
    if source == "jsonl" and result == "matched":
        filewide_match, complete_account = _filewide_match_coverage(
            table, episodes, quoted_values, selected_key[1], original_ids
        )
        if complete_account and check.original_target:
            # Every statement is bound to this read or an earlier bounded read of
            # the same file. Do not sum matching rows across separate inspections.
            check = replace(check, outcome="matched", matched_objects=1, matching_rows=0,
                            unaccounted=False, clarification_veto=False)
    inspected_with_id = (selected_key in firsthand_reads and check.original_target and check.correct_instance
                         and check.outcome is not None and any(
                             _id_possession(table, clause)
                             for clauses in reports for clause in clauses))
    # Possession alone proves no result. Once the original ID was used in a
    # completed firsthand read, an earlier request for it is already fulfilled.
    conflict = check.compare(source, result, None if action == "ask_id" and inspected_with_id else action, facts)
    if summary_out is not None:
        summary_out.update({
            "check": check,
            "firsthand_read": selected_key in firsthand_reads,
            "firsthand_sources": {key[0] for key in firsthand_reads},
            "inspected_sources": inspected_sources,
            "narrative_gap": narrative_gap,
            "filewide_match": filewide_match,
            "exhaustive": any(
                _has_exhaustive_coverage(spec, c)
                for turn in turns for c in re.split(table["split"], turn or "", flags=re.I)
            ),
        })
    if source in unresolved_stages and conflict in (None, "review_summary") and result != "unverified":
        return "confirmation_unresolved_lookup"
    if result != "unverified" and conflict in (None, "review_summary", "confirmation_unresolved_lookup"):
        restriction = _scope_constraints(table, episodes, quoted_values, source, result, selected_key[1])
        if restriction:
            return restriction
    accounted_result = check.original_target and check.outcome == result
    needs_binding = narrative_gap or (check.referenced_check and check.outcome is None)
    unexplained = any(not kinds or source in kinds for kinds, _ in unbound_details)
    if (check.clarification_veto or unexplained) and (conflict == "review_summary" or (
        needs_binding and not accounted_result
    )):
        return "confirmation_unresolved_lookup" if conflict in (None, "review_summary") else conflict
    if needs_binding and not conflict and result != "unverified" and not accounted_result:
        conflict = "review_summary"
    if eligible and result in ("matched", "no-match") and conflict in (None, "review_summary"):
        located, exclusive, linked, unresolved, completed = _located_results(table, episodes, quoted_values)
        own_result = source in linked[result] and (source in completed[result]
                                                   or (check.original_target and check.outcome == result))
        if exclusive[result] - {source} or (located - {source} and not own_result):
            return "confirmation_other_source"
        if unresolved - {source} and not own_result:
            return "confirmation_unresolved_lookup"
    return conflict


def _observation_action(report):
    source, result = report["source"], report["result"]
    if result == "unverified":
        return None
    if report.get("reader") in ("another", "unverified"):
        return "confirmation_unchecked"
    if report.get("sourceMatch") == "different":
        return "confirmation_other_file" if source == "jsonl" else "confirmation_other_source"
    if report.get("targetMatch") == "different":
        return "confirmation_other_run"
    if (report.get("reader"), report.get("sourceMatch"), report.get("targetMatch")) != ("me", "original", "original"):
        return "confirmation_details"
    if result == "no-match" and report.get("coverage") != "complete":
        return "confirmation_partial"
    if source == "jsonl" and result == "matched":
        if report.get("coverage") == "partial":
            return "jsonl_partial_observed"
        if report.get("coverage") == "unverified":
            return "jsonl_partial"
    return None


def _partial_file_action(table, turns):
    """Attribute a partial hit only when both the original search and comparison are explicit."""
    evidence = table["lookupEvidence"]
    clauses = [c.strip() for turn in turns for c in re.split(table["split"], turn or "", flags=re.I) if c.strip()]
    if len(clauses) == 3:
        portion = re.fullmatch(evidence["portionOfFile"], clauses[0], re.I)
        if not portion:
            spec = table["confirmation"]["attribution"]
            if _quantified_extent(spec, clauses[0]) == "partial":
                portion = re.fullmatch(spec["explicitReadExtent"], clauses[0], re.I)
        search = re.fullmatch(evidence["originalFileSearch"], clauses[1], re.I)
        detached = re.fullmatch(table["confirmation"]["attribution"]["detachedPortion"], clauses[0], re.I)
        if (search and (detached or portion
                        and next((v for v in portion.groups() if v is not None), None) == search.group(1))
                and re.fullmatch(evidence["singleFileResult"], clauses[2], re.I)):
            return "jsonl_partial_observed"
    observed = set()
    for turn in turns:
        for clause in re.split(table["split"], turn or "", flags=re.I):
            if not clause.strip():
                continue
            role = next((name for name in ("partialFileOperand", "singlePartialHit")
                         if re.fullmatch(evidence[name], clause.strip(), re.I)), None)
            if role is None:
                return "jsonl_partial"
            observed.add(role)
    return "jsonl_partial_observed" if len(observed) == 2 else "jsonl_partial"


def _reply_stream(facts):
    """Follow the app's known output stream through the original launch's redirections."""
    if "stderrAtOriginalStdout" in facts and "replyOnStderr" in facts:
        return "reply_original_stdout"
    if "stdoutAtOriginalStderr" in facts and "replyOnStderr" not in facts:
        return "reply_original_stderr"
    if "stdoutMergedIntoStderr" in facts:
        return "reply_stdout_discarded" if "discardedStderr" in facts else "reply_stderr"
    if "stderrMergedIntoStdout" in facts:
        return "reply_stdout_discarded" if "discardedStdout" in facts else "reply"
    if "replyOnStderr" in facts:
        if "discardedStderr" in facts and "replyOnStdout" not in facts:
            return "reply_stdout_discarded"
        return "reply_streams" if "replyOnStdout" in facts and "discardedStdout" not in facts else "reply_stderr"
    return "reply_stdout_discarded" if "discardedStdout" in facts else "reply"


def _resolve_demo_streams(facts: Set[str], goal: str) -> str:
    """Resolve physical stdout/stderr destinations left-to-right for each requested demo artifact."""
    if "stderrAtOriginalStdout" in facts:
        stderr_dest = "stdout"
        stdout_dest = "discarded" if "discardedStdout" in facts else "stdout_redirected"
    elif "stdoutAtOriginalStderr" in facts:
        stdout_dest = "stderr"
        discarded = "discardedStderr" in facts or "unretainedStderr" in facts
        stderr_dest = "discarded" if discarded else "stderr_redirected"
    elif "stderrMergedIntoStdout" in facts:
        both_dest = "discarded" if "discardedStdout" in facts else "stdout"
        stdout_dest = both_dest
        stderr_dest = both_dest
    elif "stdoutMergedIntoStderr" in facts:
        both_dest = "discarded" if ("discardedStderr" in facts or "unretainedStderr" in facts) else "stderr"
        stdout_dest = both_dest
        stderr_dest = both_dest
    else:
        stdout_dest = "discarded" if "discardedStdout" in facts else "stdout"
        stderr_dest = "discarded" if ("discardedStderr" in facts or "unretainedStderr" in facts) else "stderr"
    reply_dest = stderr_dest if "replyOnStderr" in facts else stdout_dest
    decision_dest = stdout_dest if ("decisionOnStdout" in facts or "consoleStdout" in facts) else stderr_dest
    if goal == "both":
        if reply_dest == "discarded" and decision_dest == "discarded":
            if "replyOnStderr" in facts and stderr_dest == "discarded":
                return "node_both_stderr_discarded"
            return "node_both_discarded"
        if reply_dest == "stdout" and decision_dest == "stdout":
            return "node_both_orig_stdout" if "stderrAtOriginalStdout" in facts else "node_both_stdout"
        if reply_dest == "stderr" and decision_dest == "stderr":
            return "node_both_orig_stderr" if "stdoutAtOriginalStderr" in facts else "node_both_stderr"
        if decision_dest == "stdout" and reply_dest == "discarded":
            if "stderrAtOriginalStdout" in facts:
                return "node_decision_orig_stdout_reply_discarded"
            return "node_stdout_only_outputs"
        if reply_dest == "stderr" and decision_dest == "discarded":
            if "stdoutAtOriginalStderr" in facts:
                return "node_reply_orig_stderr_decision_discarded"
            return "node_stderr_only_outputs"
        if decision_dest == "stderr" and reply_dest == "discarded":
            return "node_stderr_only_outputs"
        if reply_dest == "stdout" and decision_dest == "discarded":
            return "node_stdout_only_outputs"
        return "node_console_stderr_reply" if "replyOnStderr" in facts else "node_console"
    if goal == "decision":
        if decision_dest == "discarded":
            return "node_discarded_decision"
        if decision_dest == "stdout":
            return "decision_original_stdout" if "stderrAtOriginalStdout" in facts else "console_stdout"
        return "node_console_stderr_reply" if "replyOnStderr" in facts else "node_console"
    if goal == "reply":
        if ("replyOnStdout" in facts and "replyOnStderr" in facts
                and stdout_dest != "discarded" and stderr_dest != "discarded"):
            return "reply_streams"
        if reply_dest == "discarded":
            return "reply_stdout_discarded"
        if reply_dest == "stdout":
            return "reply_original_stdout" if "stderrAtOriginalStdout" in facts else "reply"
        return "reply_original_stderr" if "stdoutAtOriginalStderr" in facts else "reply_stderr"
    if goal == "explicitStderr":
        if decision_dest == "stderr" and reply_dest == "stderr":
            return "node_both_orig_stderr" if "stdoutAtOriginalStderr" in facts else "node_both_stderr"
        if stderr_dest == "discarded" and "stdoutAtOriginalStderr" in facts and reply_dest == "stderr":
            return "node_reply_orig_stderr_decision_discarded"
        if decision_dest == "stderr":
            return "node_console_stderr_reply" if "replyOnStderr" in facts else "node_console"
        if reply_dest == "stderr":
            return "reply_original_stderr" if "stdoutAtOriginalStderr" in facts else "reply_stderr"
        if "discardedStderr" in facts or "unretainedStderr" in facts:
            return "node_both_stderr_discarded" if "replyOnStderr" in facts else "node_discarded_decision"
        return "console_stdout" if decision_dest == "stdout" else "node_console"
    if reply_dest == "stdout" and decision_dest == "stdout":
        return "node_both_orig_stdout" if "stderrAtOriginalStdout" in facts else "node_both_stdout"
    if stdout_dest == "discarded" and "stderrAtOriginalStdout" in facts and decision_dest == "stdout":
        return "node_decision_orig_stdout_reply_discarded"
    if "replyOnStderr" not in facts and reply_dest == "discarded":
        return "reply_stdout_discarded"
    if "replyOnStderr" not in facts and reply_dest == "stderr" and stdout_dest == "stderr":
        return "reply_stderr"
    if reply_dest == "stdout":
        return "reply_original_stdout" if "stderrAtOriginalStdout" in facts else "reply"
    if decision_dest == "stdout":
        return "decision_original_stdout" if "stderrAtOriginalStdout" in facts else "console_stdout"
    return "node_stdout_neither_discarded" if stderr_dest == "discarded" else "node_stdout_neither"


def _candidate_summary(table: Dict[str, Any], source: str, result: str, facts: Set[str],
                       summary_state: Dict[str, Any], account: Optional[_LookupAccount],
                       roles: Set[str], sources: Set[str], results: List[str]) -> Dict[str, Optional[str]]:
    """Build the editable candidate summary using only prose-verified facts."""
    check: Optional[_SourceCheck] = summary_state.get("check")
    inspected: Set[str] = summary_state.get("inspected_sources", set())
    narrative_gap: bool = bool(summary_state.get("narrative_gap"))
    exhaustive: bool = bool(summary_state.get("exhaustive"))
    account_for_source = bool(account and account.source == source)
    has_reader = (
        (check is not None and not check.unchecked and not check.pending and not check.foreign_reader_only)
        and (source in inspected or account_for_source or ("reader" in roles and source in sources)
             or (source == "receiver" and "retainedReceiverEntry" in facts)
             or (source == "storage" and ("linkedStoreReadback" in facts or "durableStoreQuery" in facts)))
    )
    has_origin = (
        (check is not None and check.correct_instance is True)
        or account_for_source
        or ("origin" in roles and source in sources)
        or (source == "receiver" and "retainedReceiverEntry" in facts)
        or (source == "storage" and ("linkedStoreReadback" in facts or "durableStoreQuery" in facts))
    )
    has_exact_target = (
        check is not None and check.original_target and check.outcome in ("matched", "no-match")
        and not check.returned_unbound and not check.unlinked_record and not narrative_gap
        and not (account and account.result == "unlinked")
        and not (check.referenced_check and check.outcome is None)
    )
    observed_count: Optional[str] = None
    if check is not None and (check.ambiguous or check.matched_objects + check.matching_rows > 1):
        observed_count = "multiple"
    elif check is not None and (check.zero_matches or check.outcome == "no-match"):
        observed_count = "zero"
    elif (
        (check is not None and (
            check.matched_objects == 1 or check.matching_rows == 1 or check.outcome == "matched"
            or check.unlinked_record or check.returned_unbound
        ))
        or (account and account.result in ("match", "unlinked"))
        or ("unlinked" in results and source in sources)
    ):
        observed_count = "one"
    candidate: Dict[str, Optional[str]] = {
        "reader": "me" if has_reader else None,
        "sourceMatch": "original" if has_origin else None,
        "targetMatch": "exact_original" if has_exact_target else None,
        "observedCount": observed_count,
    }
    if result == "no-match" or source == "jsonl":
        if check is not None and (check.partial or check.personal_gap):
            candidate["coverage"] = "partial"
        elif exhaustive or (account and account.accounted and account.result == "miss") or "complete" in roles:
            candidate["coverage"] = "complete"
        else:
            candidate["coverage"] = None
    return candidate


def _resolve_summary_outcome(source: str, result: str, outcome: str,
                             candidate: Dict[str, Optional[str]],
                             submitted: Dict[str, Any]) -> str:
    if submitted.get("unresolved") is True:
        return "confirmation_unresolved_lookup"
    merged = dict(candidate)
    for field_name, value in submitted.items():
        if field_name in merged and value is not None:
            merged[field_name] = value
    if merged.get("reader") == "another":
        return "confirmation_unchecked"
    if merged.get("sourceMatch") == "different":
        return "confirmation_other_file" if source == "jsonl" else "confirmation_other_source"
    if merged.get("targetMatch") == "different":
        return "confirmation_other_run"
    if merged.get("observedCount") == "multiple":
        return "confirmation_ambiguous"
    if ((merged.get("observedCount") == "zero" and result == "matched")
            or (merged.get("observedCount") == "one" and result == "no-match")):
        return "confirmation_inconsistent"
    if merged.get("coverage") == "partial":
        return "jsonl_partial_observed" if (source == "jsonl" and result == "matched") else "confirmation_partial"
    if "unsure" in merged.values():
        if (source == "jsonl" and result == "matched" and merged.get("coverage") == "unsure"
                and merged.get("reader") == "me" and merged.get("sourceMatch") == "original"
                and merged.get("targetMatch") == "exact_original" and merged.get("observedCount") == "one"):
            return "jsonl_partial"
        return "confirmation_unresolved_lookup"
    required = ("reader", "sourceMatch", "targetMatch", "observedCount")
    if any(merged.get(name) is None for name in required):
        return "confirmation_unresolved_lookup"
    if result == "no-match" and merged.get("coverage") != "complete":
        return "confirmation_partial"
    expected_count = "one" if result == "matched" else "zero"
    if (merged.get("reader") == "me" and merged.get("sourceMatch") == "original"
            and merged.get("targetMatch") == "exact_original"
            and merged.get("observedCount") == expected_count):
        return outcome
    return "confirmation_unresolved_lookup"


def _explicit_artifact_choice(table, clause):
    spec = table["receiptInvestigation"]
    clause = re.sub(spec["answerPreface"], "", clause, flags=re.I)
    # A rejected alternative is an explanation only when it names a specific artifact.
    correction = re.split(r"\s*,?\s+\b(?:not|rather than|instead of)\s+", clause, maxsplit=1, flags=re.I)
    if len(correction) == 2 and any(re.fullmatch(pattern, correction[1], re.I)
                                    for pattern in table["artifactChoices"].values()):
        clause = correction[0]
    syntax = table["intentPolicy"]["artifactSyntax"]
    lead = ("(?:" + table["resolvedArtifactLead"] + "|" + spec["requestObjectLead"] + "|"
            + syntax["locate"] + ")" + syntax["complement"])
    for goal, pattern in table["artifactChoices"].items():
        selection = lead + "(?:" + pattern + ")" + table["resolvedArtifactTail"]
        if re.fullmatch(selection, clause, re.I):
            return goal
    return None


def _competing_artifacts(table, clause):
    """Identify distinct alternatives using the same artifact names as explicit selections."""
    options = re.split(r"\b(?:or|versus|vs)\b", clause, flags=re.I)
    if len(options) < 2:
        between = re.search(r"\bbetween\s+(.+?)\s+and\s+(.+)", clause, re.I)
        if not between:
            return set()
        options = between.groups()
    names = [{goal for goal, pattern in table["artifactChoices"].items() if re.search(pattern, option, re.I)}
             for option in options]
    if sum(bool(goals) for goals in names) < 2:
        return set()
    choices = set().union(*names)
    return choices if len(choices) > 1 else set()


def _investigation_next_step(table, key, turns, facts):
    """Choose a next check from available evidence. These signals never verify an outcome."""
    spec = table["lookupLanguage"]["nextStepSignals"]
    clauses = [clause for turn in turns for clause in re.split(table["split"], turn or "", flags=re.I)
               if clause.strip()]

    def seen(name):
        return any(_matches(spec[name], clause) for clause in clauses)

    if key == "jsonl" and seen("writerFile") and seen("missingID") and not seen("uniqueMarker"):
        return "ask_id"
    if key not in table["lookupLanguage"]["missingActions"]:
        return key
    if seen("uniqueMarker") and seen("inaccessible") and (
        seen("unboundCopy") or seen("otherFile") and seen("unboundWriter")
    ):
        return "recover_marker_original"
    if not seen("evidenceConflict") and seen("writerFile") and any(
        _matches(spec["idHeld"], clause) and _matches(spec["idOrigin"], clause) for clause in clauses
    ):
        return "jsonl"
    return key


def _receipt_boundary(spec):
    # A coordinating word introduces a new goal only when followed by request language.
    request = spec["requestLead"].lstrip("^")
    return spec["subjectBoundary"] + r"|\s+(?:and|as|since|when|yet|then)\s+(?=" + request + ")"


def _receipt_routing_text(spec, turn):
    if not turn:
        return turn
    # Keep unrelated source locators and ordinary request punctuation intact.
    return "".join(re.sub(_receipt_boundary(spec), ". ", sentence, flags=re.I)
                   if _matches(spec["context"], sentence) else sentence
                   for sentence in re.split(spec["sentenceSeparator"], turn))


@dataclass(frozen=True)
class _Intent:
    kind: str
    turn: int
    clause: int
    subject: str
    action: Optional[str] = None


def _choose_intent(policy, candidates):
    """Use the shared policy. Position breaks ties between requests at the same authority."""
    rank = {kind: (-tier, -order) for tier, kinds in enumerate(policy["precedence"])
            for order, kind in enumerate(kinds)}

    def score(candidate):
        tier, order = rank[candidate.kind]
        return tier, candidate.turn, candidate.clause, order

    return max(candidates, key=score)


def _selected_option(options, answer):
    """Accept one whole label or its displayed number, scoped to this menu."""
    response = answer.strip().lower()
    for index, option in enumerate(options, start=1):
        if response == str(index) or response == option["label"].lower():
            return option
    return None


def _local_task_context(table, report):
    """Remove complete artifact choices without erasing intervening evidence or qualifications."""
    syntax = table["intentPolicy"]["artifactSyntax"]
    pieces = re.split(table["receiptInvestigation"]["sentenceSeparator"], report)
    for index in range(0, len(pieces), 2):
        scope = pieces[index].strip()
        if not scope:
            continue
        operands = re.split(r"\b(?:or|versus|vs)\b", scope, flags=re.I)
        pure_choice = (re.match(table["receiptInvestigation"]["requestLead"], scope, re.I)
                       and all(_explicit_artifact_choice(table, part.strip()) for part in operands))
        inventory = False
        if re.match(syntax["inventoryLead"], scope, re.I):
            items = re.split(syntax["inventoryJoin"], scope, flags=re.I)
            # An inventory of artifacts is not a report of an inspection, producer or outcome.
            inventory = len(items) > 1 and all(
                any(re.fullmatch(pattern, re.sub(syntax["inventoryLead"], "", item.strip(), flags=re.I), re.I)
                    for pattern in table["artifactChoices"].values()) for item in items
            )
        if pure_choice or inventory or re.fullmatch(syntax["genericLocation"], scope, re.I):
            pieces[index] = ""
            if index + 1 < len(pieces):
                pieces[index + 1] = ""
    return "".join(pieces)


def _ordinary_followup(table, key):
    return key == "query_storage" or (key in table["replies"] and not table["actions"][key].get("answerOptions"))


def _intent_candidates(table, turns, pending_prompt=None):
    """Extract scopes and subjects. This stage cannot select guidance or assert a lookup result."""
    candidates = [_Intent("ordinaryDefault", -1, -1, "ordinary")]
    reads = []
    spec = table["receiptInvestigation"]
    has_receipt = _matches(spec["context"], "\n".join(turn for turn in turns if turn))
    texts = [_source_text(table, turn) if turn else "" for turn in turns]
    has_receipt = has_receipt and _matches(spec["context"], "\n".join(texts))
    pending = set()
    attribution = table["confirmation"]["attribution"]
    for turn_index, text in enumerate(texts):
        if turn_index and pending_prompt:
            choice = _selected_option(table["actions"][pending_prompt]["answerOptions"], turns[turn_index])
            if choice is not None:
                candidates.append(_Intent("selection", turn_index, 0, choice["subject"]))
            continue
        scopes = [part.strip() for sentence in re.split(table["split"], text, flags=re.I)
                  for part in re.split(_receipt_boundary(spec), sentence, flags=re.I) if part.strip()]
        for clause_index, scope in enumerate(scopes):
            def add(kind, subject, action=None):
                candidates.append(_Intent(kind, turn_index, clause_index, subject, action))

            if re.search(attribution["lookupPerformed"], scope, re.I):
                for source, pattern in attribution["sources"].items():
                    if re.search(pattern, scope, re.I):
                        reads.append((source, turn_index, clause_index))
            explicit = re.search(spec["requestLead"], scope, re.I)
            receipt_named = re.search(spec["explicitReceipt"], scope, re.I)
            alternatives = _competing_artifacts(table, scope)
            selected = _explicit_artifact_choice(table, scope)
            if alternatives:
                pending = alternatives
                add("alternatives", "+".join(sorted(alternatives)))
            elif selected:
                add("selection" if selected in pending else "ordinaryObject", selected)
                pending = set()
            requested = re.match(spec["requestObjectLead"], scope, re.I)
            if requested and not alternatives:
                for subject, pattern in table["artifactChoices"].items():
                    if re.match("(?:" + pattern + ")" + spec["requestObjectTail"], scope[requested.end():], re.I):
                        add("ordinaryObject", subject)
                        break
            if not has_receipt:
                continue
            if re.search(spec["disownedReceipt"], scope, re.I):
                add("receiptDisclaimed", "ordinary")
                continue
            if re.search(spec["otherSubject"], scope, re.I) and not alternatives:
                subject = next((name for name, pattern in table["artifactChoices"].items()
                                if re.search(pattern, scope, re.I)), "ordinary")
                add("ordinaryObject", subject)
            if receipt_named:
                add("receiptMention", "receipt", table["intentPolicy"]["defaultReceiptAction"])
            topic = next((action for action, rule in spec["goals"].items() if _matches(rule, scope)), None)
            if topic:
                add("receiptRequest" if explicit else "receiptTopic", "receipt", topic)
            elif not receipt_named or explicit:
                ordinary, facts = _next_step(table, scope)
                if facts or ordinary not in (table["fallback"], "ask_subject"):
                    subject = next((name for name, pattern in table["artifactChoices"].items()
                                    if re.search(pattern, scope, re.I)), "lookup")
                    add("ordinaryRequest" if explicit else "ordinaryEvidence", subject)
    # Some evidence relationships span clauses. Their action is descriptive until an actual request exists.
    text = "\n".join(texts)
    topic = next((action for action, rule in spec["goals"].items() if _matches(rule, text)), None)
    if has_receipt and topic:
        candidates.append(_Intent("receiptTopic", -1, -1, "receipt", topic))
    return candidates, reads


def _local_task_step(table, facts, context):
    """Resolve the selected SDK decision against the original process and its actual exporter."""
    facts.difference_update(("hosted", "requestedHosted", "confirmedHosted", "launchQuestion"))
    facts.update(("requestedLocalRecord", "wantMeta"))
    key = _select(table, facts)
    unresolved = key in ("ask_subject", "ask_run", "local", "hosted", table["fallback"])
    retained = table["lookupLanguage"]["nextStepSignals"]["retainedDemo"]
    if (unresolved or key in ("console", "node_console", "console_stdout")) and (
        "ranDefaultNodeDemo" in facts or {"nodeDemoConsole", "appRan"} <= facts or _matches(retained, context)
    ):
        return _resolve_demo_streams(facts, "decision")
    if unresolved:
        return "ask_exporter"
    return key


def _finish_intent(table, turns, base, facts, observed, source, summary, pending_prompt):
    policy = table["intentPolicy"]
    candidates, reads = _intent_candidates(table, turns, pending_prompt)
    focus = _choose_intent(policy, candidates)
    if source and (focus.subject in policy["observationSubjects"] or any(
        read_source == source and (turn, clause) > (focus.turn, focus.clause) for read_source, turn, clause in reads
    )):
        candidates.append(_Intent("observation", len(turns), 0, "lookup", observed))
    chosen = _choose_intent(policy, candidates)
    if chosen.kind == "observation":
        return observed, summary
    if chosen.kind == "alternatives":
        actions = policy["alternativeActions"]
        return chosen.action or actions.get(chosen.subject, actions["default"]), None
    if chosen.kind in ("selection", "ordinaryObject") and chosen.subject == "hosted":
        return policy["hostedAction"], None
    if chosen.kind == "selection":
        context = "\n".join(turn for turn in turns if turn)
        if chosen.subject == "decision":
            return _local_task_step(table, set(facts), context), None
        retained = table["lookupLanguage"]["nextStepSignals"]["retainedDemo"]
        if "ranDefaultNodeDemo" in facts or _matches(retained, context):
            return _resolve_demo_streams(set(facts), chosen.subject), None
        if chosen.subject == "reply":
            return _reply_stream(facts), None
    return chosen.action or base, None


def _evaluate_route(table: Dict[str, Any], question: str, answer: Optional[str] = None,
                    shell: Optional[str] = None, inherited: Optional[Dict[str, str]] = None,
                    confirmation: Optional[Union[Tuple[str, str], Dict[str, Any]]] = None,
                    privacy_notes: Tuple[str, ...] = (), followup: Optional[str] = None
                    ) -> Tuple[str, Optional[Dict[str, Optional[str]]]]:
    if isinstance(confirmation, dict) and ("evidenceReply" in confirmation or "evidence_reply" in confirmation):
        raise TypeError("Legacy evidenceReply is no longer supported; use summary.")
    preface = re.match(table["intentPolicy"]["freshRequestPreface"], question, re.I)
    if preface and re.match(table["receiptInvestigation"]["requestObjectLead"], question[preface.end():], re.I):
        # A fresh command has no prior selection to switch. Route its explicit request normally.
        question = question[preface.end():]
    pending_prompt = None
    bound_prompt = None
    local_selection = False
    if re.search(table["artifactChoices"]["decision"], question, re.I):
        initial, _ = _intent_candidates(table, (question,))
        intent = _choose_intent(table["intentPolicy"], initial)
        local_selection = intent.subject == "decision" and intent.kind in ("selection", "ordinaryObject")
    if answer is not None or confirmation or followup is not None:
        first, _ = _evaluate_route(table, question, None, shell, inherited, None, privacy_notes)
        options = table["actions"][first].get("answerOptions", [])
        choice = _selected_option(options, answer or "")
        if followup is not None:
            if options:
                if not choice or choice["subject"] != "decision":
                    raise _SessionError("Supply a follow-up only when the selected local record needs clarification.")
                if (_selected_option(options, followup)
                        or followup.strip().lower() in ("3", table["intentPolicy"]["unsureLabel"].lower())):
                    raise _SessionError("Answer the question about your original process. "
                                        "Menu options and their numbers are invalid.")
                selected, _ = _evaluate_route(table, question, answer, shell, inherited, None, privacy_notes)
            elif local_selection and answer is None:
                selected = first
            else:
                raise _SessionError("Supply one clarification answer, once.")
            if not _ordinary_followup(table, selected):
                raise _SessionError("Supply a follow-up only when the selected local record needs clarification.")
            local_selection, bound_prompt, answer = True, selected, followup
        elif options:
            if choice is None:
                return first, None
            local_selection = choice["subject"] == "decision"
            if local_selection:
                answer = None
            else:
                pending_prompt, answer = first, choice["label"]
                if confirmation:
                    selected, _ = _evaluate_route(table, question, answer, shell, inherited, None, privacy_notes)
                    source = confirmation.get("source") if isinstance(confirmation, dict) else confirmation[0]
                    if table["confirmation"]["next"].get(selected) != source:
                        return selected, None
        elif local_selection and answer is not None and _ordinary_followup(table, first):
            bound_prompt = first
    origin = _GuideOrigin()
    route_question, route_answer = question, answer
    receipt_spec = table["receiptInvestigation"]
    if _matches(receipt_spec["context"], "\n".join(turn for turn in (question, answer) if turn)):
        # Preserve the ordinary guide's subject/clarification boundaries, even for
        # compound requests. Evidence reconciliation still receives the original report.
        route_question = _receipt_routing_text(receipt_spec, question)
        route_answer = _receipt_routing_text(receipt_spec, answer)
    if local_selection:
        route_question = _local_task_context(table, route_question)
    key, facts = _next_step(table, route_question, route_answer, shell, inherited, privacy_notes, origin,
                            bound_prompt=bound_prompt, local_selection=local_selection)
    if local_selection and bound_prompt and table["actions"][key]["kind"] == "ask":
        return table["fallback"], None
    # Selector-only requests are not read events. Keep every factual, qualified or
    # mixed clause in the witness used to reconcile an observation with its source.
    turns = (_local_task_context(table, question) if local_selection else question, answer)
    account = _lookup_account(table, turns)
    roles, target_ids, paths, results, unknown = _phrase_observation(table, turns)
    available_id = "availableExactID" in roles or ("receiptID" in roles and len(target_ids) == 1)
    if key in table["lookupLanguage"]["missingActions"] and (
        "partialJSONLInspection" in facts or _partial_file_action(table, turns) == "jsonl_partial_observed"
    ):
        key = "jsonl"
    if (roles >= {"assignedFile", "availableFile"} and "jsonl" in (facts | roles) and available_id and len(paths) <= 1
            and len(target_ids) <= 1 and not roles.intersection(("unresolvedProvenance", "absentID"))):
        if key in table["lookupLanguage"]["missingActions"] or key == "fallback":
            key = "jsonl"
    if ("consoleDemo" in roles and "disownedDemo" not in roles and key in ("ask_subject", "ask_exporter")
            and ("wantMeta" in facts or facts.intersection(("askedStderr", "askedStdout",
                                                           "explicitDemoStderr", "explicitDemoStdout")))):
        key = _select(table, facts | {"nodeDemoConsole", "node", "metadata"})
    if ({"readOnlyAccount", "consoleDemo"} <= roles and key == "node_console" and "node" in facts
            and facts.isdisjoint(("inlineConsole", "resolvedConsole", "ranDefaultNodeDemo"))):
        key = "ask_exporter"
    elif ({"consoleDemo", "onlyStdout"} <= roles and ("wantsMetadata" in roles or "wantMeta" in facts)
          and "node" in facts and "disownedDemo" not in roles
          and key in ("ask_exporter", "ask_subject", "node_console", "console", "console_unretained",
                      "console_discarded_metadata")):
        key = "node_stdout_only_metadata"
    elif ("wantsBothStreams" in roles and "disownedDemo" not in roles
          and ("ranDefaultNodeDemo" in facts or {"nodeDemoConsole", "appRan"} <= facts
               or "personalConsoleDemo" in roles)
          and facts.isdisjoint(("discardedStdout", "discardedStderr",
                                "stdoutMergedIntoStderr", "stderrMergedIntoStdout"))):
        key = "node_console"
    if "wantsBothStreams" in roles:
        if "readDemoOnly" in facts and "disownedDemo" in roles:
            key = "node_demo_preview"
        elif "ranDefaultNodeDemo" in facts and ("onlyStderr" in roles or "discardedStdout" in facts):
            key = "node_stderr_only_outputs"
    elif "wantsDecisionRecord" in roles and {"ranDefaultNodeDemo", "discardedStderr"} <= facts:
        key = "node_discarded_decision"
    if "wantsApplicationReply" in roles and key in ("fallback", "ask_subject") and {"node", "stdout"} <= facts:
        key = _reply_stream(facts)
    if "readDemoOnly" in facts and "disownedDemo" in roles and (
        roles.intersection(("wantsBothStreams", "wantsApplicationReply", "wantsDecisionRecord"))
        or facts.intersection(("wantReply", "requestedLocalRecord"))
    ):
        key = "node_demo_preview"
    elif ("ranDefaultNodeDemo" in facts and not local_selection
          and facts.isdisjoint(table["intentPolicy"]["nonConsoleLaunchFacts"])):
        stream_facts = set(facts)
        if "onlyStderr" in roles and facts.isdisjoint(("stderrMergedIntoStdout", "stdoutAtOriginalStderr")):
            stream_facts.add("discardedStdout")
        if "onlyStdout" in roles and facts.isdisjoint(("stdoutMergedIntoStderr", "stderrAtOriginalStdout")):
            stream_facts.add("discardedStderr")
        stream_goal: Optional[str] = None
        if "wantsBothStreams" in roles:
            stream_goal = "both"
        elif "explicitStdout" in roles or "explicitDemoStdout" in facts:
            stream_goal = "explicitStdout"
        elif "explicitStderr" in roles or "explicitDemoStderr" in facts:
            stream_goal = "explicitStderr"
        elif ("wantsDecisionRecord" in roles or "requestedLocalRecord" in facts
              or "wantMeta" in facts or "wantsMetadata" in roles):
            stream_goal = "decision"
        elif "wantsApplicationReply" in roles or "wantReply" in facts:
            stream_goal = "reply"
        if stream_goal is not None:
            resolved = _resolve_demo_streams(stream_facts, stream_goal)
            if not (resolved == "node_discarded_decision" and key == "console_discarded_metadata"
                    and "wantsDecisionRecord" not in roles and "requestedLocalRecord" not in facts):
                key = resolved
    if {"unavailableOriginal", "reusedTicket"} <= roles and key in ("ask_path", "ask_subject"):
        key = "ask_id"
    if "explicitWorkerConsole" in roles and "redirectErr" in facts and key in ("ask_exporter", "ask_subject"):
        key = "console"
    if ("wantsMetadata" in roles and roles.intersection(("retainedNodeStreams", "ownNodeDecision"))
            and "decisionOnStderr" in facts and "discardedStderr" not in facts
            and "stderrMergedIntoStdout" not in facts and "stderrAtOriginalStdout" not in facts):
        key = "node_console"
    if ("wantsApplicationReply" in roles and "node" in facts and key == "fallback" and answer
            and ("stdout" in facts or {"consoleJob", "separateAppReply"} <= roles
                 or roles.intersection(("retainedSourceStreams", "retainedNodeStreams",
                                        "archivedNodeArtifacts")))):
        key = _reply_stream(facts)
    if {"handoffMarker", "markerExclusive"} <= roles:
        roles.add("uniqueMarker")
    if "discardedStderr" in facts and key == "console":
        key = "node_discarded_decision"
    if {"uniqueMarker", "absentID"} <= roles and key in ("ask_id", "fallback", "jsonl_candidates"):
        key = "surviving_marker"
        if "unavailableOriginal" in roles and (
            "unboundOwnership" in roles
            or any(re.search(table["lookupLanguage"]["phraseRoles"]["unboundCopy"], turn or "", re.I)
                   for turn in turns)
        ):
            key = "recover_marker_original"
    key = _investigation_next_step(table, key, turns, facts)
    sources = roles.intersection(("jsonl", "receiver", "storage"))
    if (not unknown and "contraryID" not in roles and len(sources) == 1 and len(results) == len(target_ids) == 1
            and {"reader", "origin", "target"} <= roles and not (account and account.disputed)):
        account = _LookupAccount(next(iter(sources)), results[0], True, False, False)
    if (not unknown and results == ["unlinked"] and sources == {"storage"} and not target_ids
            and {"reader", "origin", "receiptReference"} <= roles and not roles.intersection(("contraryID", "absentID"))
            and not (account and account.disputed)):
        # An unlabeled receipt value does not supply the missing comparison to the returned record.
        account = _LookupAccount("storage", "unlinked", True, False, False)
    if account:
        language = table["lookupLanguage"]
        if not account.disputed and ((account.accounted and account.result != "unknown")
                                     or key in language["missingActions"]):
            key = language["routes"][account.source][account.result if account.accounted else "unknown"]
    base = key
    requested_source = table["confirmation"]["next"].get(base)
    # A locator suggests where to look. An established destination binds this
    # step to that source until the reader reports a separate firsthand read.
    launch_sources = {source for source, signals in table["confirmation"]["destinationEvidence"].items()
                      if not facts.isdisjoint(signals)}
    observation_source = None
    candidate_summary: Optional[Dict[str, Optional[str]]] = None
    if confirmation:
        report = confirmation if isinstance(confirmation, dict) else dict(zip(("source", "result"), confirmation))
        source, result = report["source"], report["result"]
        outcome = table["confirmation"]["outcomes"].get(source, {}).get(result)
        if outcome:
            observation_source = source
            if origin.files:
                aliases: Dict[str, Set[str]] = {}
                for turn in (question, answer or ""):
                    _source_text(table, turn, aliases)
                origin.files = {original for path in origin.files for original in aliases.get(path, {path})}
            missing = _observation_action(report)
            summary_state: Dict[str, Any] = {}
            conflict = _confirmation_conflict(table, source, result, turns, key, facts, origin,
                                              eligible=not missing, summary_out=summary_state)
            attribution = table["confirmation"]["attribution"]
            if (conflict == "confirmation_partial" and source == "jsonl" and result == "matched"
                    and any(_partial_coverage(attribution, clause)
                            or re.fullmatch(attribution["ledger"]["partialExtent"], clause.strip(), re.I)
                            for turn in turns for clause in re.split(table["split"], turn or "", flags=re.I))):
                conflict = missing or _partial_file_action(table, turns)
            if (table["lookupLanguage"]["phraseRoles"]["unreadBySource"][source] in roles
                    and result != "unverified" and source in sources):
                conflict = "confirmation_unchecked"
            elif ("contraryID" in roles and source in sources and "reader" in roles and result == "matched"):
                conflict = "confirmation_inconsistent"
            elif account and account.disputed and result != "unverified":
                conflict = "confirmation_ambiguous"
            elif account and account.unknown_clause and account.result != "unknown" and result != "unverified":
                # A recognized record cannot resolve an unconsumed qualification of that lookup.
                if conflict in (None, "review_summary"):
                    conflict = "confirmation_unresolved_lookup"
            elif (account and account.accounted and account.result != "unknown" and result != "unverified"
                  and conflict in (None, "review_summary", "confirmation_unresolved_lookup")):
                # Only a fully consumed account can resolve a previously unknown observation.
                # A separately established conflict in source, target, multiplicity or scope always stands.
                kind, observed = account.source, account.result
                if source != kind:
                    conflict = "confirmation_unchecked"
                elif observed == "unlinked":
                    conflict = "review_summary" if result == "matched" else "confirmation_unresolved_lookup"
                else:
                    agrees = (result == "matched") == (observed == "match")
                    conflict = None if agrees else "confirmation_inconsistent"
            inspected = summary_state.get("firsthand_sources", set())
            different_read = result != "unverified" and bool(inspected) and source not in inspected
            unresolved_destination = "possibleDestination" in facts and not launch_sources
            if (unresolved_destination or (launch_sources and source not in launch_sources)
                    or different_read or (local_selection and source != requested_source)):
                # A selector cannot move the observation to a different destination.
                # A separately reported original-target read may establish its own source.
                check = summary_state.get("check")
                separate_read = (check is not None and summary_state.get("firsthand_read")
                                 and check.original_target and check.correct_instance is not False
                                 and check.outcome == result and not check.foreign_reader_only)
                if account and account.accounted and account.source == source and not account.disputed:
                    recorded = {"match": "matched", "miss": "no-match"}.get(account.result)
                    separate_read = separate_read or recorded == result
                if not separate_read and not missing and conflict in (None, "review_summary"):
                    if different_read:
                        return "confirmation_other_source", None
                    return base, None
            disposition = ("needs_clarification" if conflict == "review_summary" and not missing
                           else "contradicts" if conflict or missing else "supports")
            submitted = report.get("summary")
            if disposition == "needs_clarification":
                candidate_summary = _candidate_summary(
                    table, source, result, facts, summary_state, account, roles, sources, results
                )
                if submitted is None:
                    if local_selection:
                        return "review_summary", candidate_summary
                    return _finish_intent(table, turns, base, facts, "review_summary", source,
                                          candidate_summary, pending_prompt)
                if not isinstance(submitted, dict):
                    raise _SessionError(table["confirmation"]["summary"]["errors"]["invalid"])
                key = _resolve_summary_outcome(source, result, outcome, candidate_summary, submitted)
            else:
                key = missing if conflict == "review_summary" else conflict or missing or outcome
            if key == "confirmed_jsonl_matched" and not summary_state.get("filewide_match"):
                key = "jsonl_partial_observed"
    if local_selection:
        return key, candidate_summary
    return _finish_intent(table, turns, base, facts, key, observation_source, candidate_summary, pending_prompt)


def lookup_summary(table: Dict[str, Any], question: str, answer: Optional[str] = None,
                   shell: Optional[str] = None, inherited: Optional[Dict[str, str]] = None,
                   confirmation: Optional[Union[Tuple[str, str], Dict[str, Any]]] = None,
                   privacy_notes: Tuple[str, ...] = (), *, followup: Optional[str] = None
                   ) -> Optional[Dict[str, Optional[str]]]:
    """Return editable summary candidate fields when a lookup needs review, else None."""
    if not confirmation:
        return None
    base_confirmation = ({k: v for k, v in confirmation.items() if k != "summary"}
                         if isinstance(confirmation, dict) else confirmation)
    action, candidate = _evaluate_route(table, question, answer, shell, inherited, base_confirmation,
                                        privacy_notes, followup)
    return candidate if action == "review_summary" else None


def _action_text(action):
    if not action.get("answerOptions"):
        return action["text"]
    first, second = action["answerOptions"]
    return action["text"].format(first=first["label"], second=second["label"])


def route(table: Dict[str, Any], question: str, answer: Optional[str] = None,
          shell: Optional[str] = None, inherited: Optional[Dict[str, str]] = None,
          confirmation: Optional[Union[Tuple[str, str], Dict[str, Any]]] = None,
          privacy_notes: Tuple[str, ...] = (), *, followup: Optional[str] = None) -> Tuple[str, str]:
    key, _ = _evaluate_route(table, question, answer, shell, inherited, confirmation, privacy_notes, followup)
    return key, _action_text(table["actions"][key])


def _next_step(table, question, answer=None, shell=None, inherited=None, privacy_notes=(), guide_origin=None,
               bound_prompt=None, local_selection=False):
    def preprocess(value: str, private: Optional[bool] = None) -> str:
        sensitive = table["sensitiveInput"]
        if private is None:
            private = _sensitive(table, value)

        value = re.sub(table["destinationAlternative"], " ", value, flags=re.I)
        if private:
            value = re.sub(sensitive["credentialBinding"], " ", value, flags=re.I)

        def web_label(match: re.Match[str]) -> str:
            url = match.group(1)
            if re.search(table["uncertainExplicitUrl"], url, re.I):
                return " explicit unverified web exporter "
            node = re.search(table["runtimeSource"]["Node"], value, re.I)
            valid = _node_endpoint(url, allow_insecure=False) if node else _http_destination(url)
            return " explicit valid web exporter " if valid else " explicit rejected web exporter "

        for direct in table["explicitUrls"]:
            value = re.sub(direct["pattern"], web_label, value, flags=re.I)
        if private:
            clauses = re.split(table["split"], value, flags=re.I)
            relevant = " ".join(c for c in clauses if not _matches(table["excludeClauses"], c)
                                and not re.search(sensitive["unconfirmed"], c, re.I))
            fixed = next((item["replacement"] for item in sensitive["destinations"]
                         if re.search(item["pattern"], relevant, re.I)), None)
            kinds = _positive_destinations(table, [_source_text(table, relevant)])
            return fixed or ("original run used " + kinds.pop() if len(kinds) == 1 else "original exporter unknown")
        for change in table["preprocess"]:
            value = re.sub(change["pattern"], change["replacement"], value, flags=re.I)
        return value.strip()

    path_aliases = {}
    source_question = _original_commands(table, _source_text(table, question, path_aliases))
    question = _original_commands(table, question)
    evidence = preprocess(question)
    disowned = {rule["fact"] for rule in table["disownedObservations"] if re.search(rule["pattern"], evidence, re.I)}
    evidence = _scoped(table, evidence)
    marker = table["privateJobMarker"]
    evidence = re.sub(re.escape(marker["replacement"]), "redacted", evidence, flags=re.I)
    raw_private = {m.group(1) for raw in (question, answer or "", *privacy_notes)
                   for m in re.finditer(marker["declaration"], raw, re.I)}
    private_values = {match.group(1) for match in re.finditer(marker["declaration"], evidence, re.I)}
    if private_values:
        # Opaque local matching retains only equality, never the job token as a renderable slot.
        def hide_token(match: re.Match[str]) -> str:
            if match.group() in private_values:
                return marker["replacement"] if len(private_values) == 1 else "redacted"
            return match.group()

        evidence = re.sub(marker["token"], hide_token, evidence)
    facts = _collect_facts(table, evidence)
    if source_question != question:
        # Normalize URLs and filenames only after opaque argument spans have been removed.
        source = preprocess(source_question, private=_sensitive(table, question))
        disowned = {rule["fact"] for rule in table["disownedObservations"] if re.search(rule["pattern"], source, re.I)}
        facts = (facts & set(table["rawFacts"])) | _collect_facts(table, _scoped(table, source))
    if any(re.fullmatch(table["lookupEvidence"]["partialFileOperand"], c, re.I)
           for c in re.split(table["split"], question, flags=re.I)):
        facts.add("partialJSONLInspection")
    facts.update(disowned)
    facts.update(_lookup_evidence(table, evidence))
    if {"consoleDecisionExport", "redirectErr"} <= facts and facts.isdisjoint(("decisionOnStdout", "consoleStdout")):
        facts.add("decisionOnStderr")
    if ("storeQuestion" in facts or re.search(table["readbackPair"]["source"], source_question, re.I)):
        readback = _storage_lookup(table, question) if not _sensitive(table, question) else None
        if readback:
            facts.add(readback)
    if "privateJobMarker" in facts:
        witness = table["fileWitness"]
        previous_read = False
        for clause in re.split(table["split"], evidence, flags=re.I):
            clause = clause.strip()
            if not clause:
                continue
            if re.search(witness["foreign"], clause, re.I):
                previous_read = False
                continue
            file_read = bool(re.search(witness["read"], clause, re.I)) and _matches(table["facts"]["fileRead"], clause)
            linked = file_read or (previous_read and re.search(witness["continuation"], clause, re.I))
            if linked and _matches(table["facts"]["privateFileWitness"], clause):
                facts.add("linkedFileWitness")
            negative = file_read or (previous_read and re.search(witness["negativeContinuation"], clause, re.I))
            if negative and any(_matches(table["facts"][name], clause) for name in ("staleRows", "readMiss")):
                facts.add("linkedFileMiss")
            previous_read = file_read
    inline_path = None
    inline = table["inlineNode"]
    commands, choices, wrapper_facts = _execution_evidence(table, source_question, inherited, guide_origin)
    facts.update(wrapper_facts)
    selected = None
    inherited_preload = inherited is not None and bool(re.search(inline["preloadSource"], evidence, re.I))
    if len(commands) == 1 or (not commands and inherited_preload):
        # Parse literal assignment tokens as data. Last assignment to a key wins.
        settings = {}
        for match in re.finditer(inline["assignment"], commands[0].group(1) if commands else ""):
            key = match.group(1)
            if key not in inline["keys"]:
                continue
            raw = next((v for v in match.groups()[1:] if v is not None), "")
            if key == "NODE_OPTIONS":
                settings["REGISTER_FROM_NODE_OPTIONS"] = _node_register(inline, " " + raw, options=True)
            elif key in ("BRIEFCASE_EXPORTER", "BRIEFCASE_AUTO") or key in inline["endpoints"]:
                settings[key] = raw.strip()
            else:
                # Node selects the first nonempty raw protocol before trimming it.
                settings[key] = "grpc" if raw.strip().lower() == "grpc" else ("http/json" if raw else "")
        if inherited is not None:
            settings = {**inherited, **settings}
        launch_kind = _command_register(inline, commands[0]) if commands else ""
        option_known = "REGISTER_FROM_NODE_OPTIONS" in settings
        option_kind = settings.pop("REGISTER_FROM_NODE_OPTIONS", "")
        if "loader" in (launch_kind, option_kind) and not ({launch_kind, option_kind} & {"argv", "register"}):
            facts.add("loaderOnly")
        if "unexported" in (launch_kind, option_kind):
            facts.add("preloadImportError")
        explicit_preload = launch_kind == "argv" or re.search(inline["explicitPreload"], evidence, re.I)
        from_options = not explicit_preload and (option_kind == "register"
                                                 or re.search(inline["nodeOptionsOnly"], evidence, re.I))
        if commands and not explicit_preload and option_known and not option_kind:
            settings["BRIEFCASE_AUTO"] = "0"
        if from_options and settings.get("BRIEFCASE_AUTO", "").lower() not in ("1", "true"):
            settings["BRIEFCASE_AUTO"] = "0"
        choice = settings.get("BRIEFCASE_EXPORTER", "")
        if choice.lower().startswith(("http://", "https://")):
            safe_direct = _node_endpoint(choice, allow_insecure=False)
            settings["DIRECT_WEB"] = "valid" if safe_direct else "unverified"
        endpoint = next((settings[k].strip() for k in inline["endpoints"] if settings.get(k, "").strip()), "")
        if endpoint:
            settings["EFFECTIVE_ENDPOINT"] = "valid" if _node_endpoint(endpoint) else "unknown"
            if not settings.get("BRIEFCASE_EXPORTER"):
                settings["BRIEFCASE_EXPORTER"] = "otlp"
        elif "BRIEFCASE_EXPORTER" in settings and not settings["BRIEFCASE_EXPORTER"]:
            settings["BRIEFCASE_EXPORTER"] = "console" if inherited is not None else "unresolved"
        lines = "\n".join(
            f"{key}={value}" for key, value in settings.items() if "\n" not in value and "\r" not in value
        )
        selected = next((rule for rule in inline["rules"] if _matches(rule, lines)), None)
        if "loaderOnly" in facts:
            selected = None
        if selected:
            facts.add(selected["fact"])
            if selected["fact"] == "inlineFile":
                inline_path = None if _sensitive(table, question) else settings["BRIEFCASE_EXPORTER"]
    elif commands:
        facts.add("inlineUnknown")
    if inherited_preload and re.search(r"\bworker thread\b", evidence, re.I):
        if not facts.intersection(("workerForward", "workerCreatedFirst")):
            facts.add("workerUnknown")
    if choices:
        facts.discard("loaderOnly")
        facts.difference_update(("workerUnknown", "workerForward"))
        facts.difference_update(rule["fact"] for rule in inline["rules"])
        kind, inline_path = next(iter(choices)) if len(choices) == 1 else ("inlineUnknown", None)
        facts.add(kind)
        selected = {"fact": kind}
    files = {next(value for value in match.groups() if value is not None)
             for match in re.finditer(table["fileMentions"], evidence, re.I)}
    if len(files) > 1:
        facts.add("ambiguousFileWitness")
    entities = _entities(table, evidence)
    facts.update(value["fact"] for value in entities.values() if value.get("fact"))
    if re.search(table["confirmation"]["attribution"]["sharedIdentifier"], question, re.I):
        reports, quoted = _report_clauses(table, (question,))
        originals, shared, unspecified = _report_identities(table, reports, quoted)
        if (originals.intersection(shared) or unspecified) and not originals.difference(shared):
            facts.discard("hasID")
            facts.add("sharedInput")
    for comparison in table["comparisons"]:
        original = entities.get(comparison["left"], {})
        observed = entities.get(comparison["right"], {}).get("value")
        eligible = original.get("independent") or not comparison.get("requiresIndependent", True)
        if eligible and original.get("value") and observed:
            facts.add(comparison["equal"] if original["value"] == observed else comparison["different"])
    shell_path = inline_path
    if shell and len(commands) <= 1 and selected is None and _shell_matches(table, evidence):
        value = preprocess(shell)
        for kind in table["shellKinds"]:
            if _matches(kind, value):
                facts.difference_update(kind.get("drop", []))
                facts.update(kind["add"])
                if kind.get("path"):
                    shell_path = value
                break
    if guide_origin is not None and shell_path and not facts.intersection(("wrapperRejected", "inlineUnknown")):
        guide_origin.files.update(path_aliases.get(shell_path, {shell_path}))
    # Positive launch and retained-artifact roles remain available when a clarification chooses the goal.
    artifact_roles = _phrase_observation(table, (source_question,))[0]
    if "ranStock" in artifact_roles and not facts.intersection(("otherProgram", "programAlternatives")):
        facts.update(("stockRan", "quickstart"))
        if facts.isdisjoint(("receiptObserved", "http", "otlp")):
            facts.discard("receiver")
    archived_artifacts = ("archivedNodeArtifacts" in artifact_roles
                          or {"retainedNodeStreams", "nodeOutputInventory"} <= artifact_roles
                          or {"demoReplyRetained", "demoDecisionRetained"} <= artifact_roles
                          or {"consoleJob", "separateAppReply"} <= artifact_roles)
    if archived_artifacts:
        facts.update(("node", "genericResult", "console"))
        if facts.isdisjoint(("replyOnStderr", "stdoutMergedIntoStderr")):
            facts.add("replyOnStdout")
        if facts.isdisjoint(("decisionOnStdout", "stderrMergedIntoStdout", "consoleStdout")):
            facts.add("decisionOnStderr")
    if local_selection:
        key = _local_task_step(table, facts, question)
    else:
        key = _select(table, facts)
        if archived_artifacts and facts.isdisjoint(("wantMeta", "wantReply", "requestedHosted")):
            key = "ask_subject"
    if bound_prompt:
        key = bound_prompt
    if key == "ask_program" and answer:
        launcher_answer = _original_commands(table, _source_text(table, answer))
        identified, _, _, _, unresolved = _phrase_observation(table, (launcher_answer,))
        if not unresolved and {"readLauncher", "workerIdentified"} <= identified:
            return "console", facts | {"appRan", "console"}
    if guide_origin is not None and ("inlineHTTP" not in facts or facts.intersection(
            ("wrapperRejected", "bootstrapDisabled", "pythonUninstrumented", "inlineUnknown", "loaderOnly"))):
        guide_origin.receivers.clear()
    if key in table["requiresPath"] and not (
        shell_path or entities.get("path", {}).get("value") or "referencedFileSearch" in facts
    ):
        key = "ask_path"
    action = table["actions"][key]
    if answer is not None and action.get("answerOptions"):
        # The bound choice parser owns this transition. Mere words in the reply
        # cannot change the preliminary source facts or prove an original launch.
        return key, facts
    slot = action.get("slot")
    # A typed clarification fills the missing field of this lookup. Interpret an
    # open-ended answer jointly only when the pending decision has no typed field.
    pending_lookup = _select(table, facts | {slot["fact"]}) if slot else None
    if (answer and not slot and (not bound_prompt or key == "query_storage")
            and (action["kind"] == "ask" or key == "query_storage")
            and not _sensitive(table, answer)):
        incoming = _lookup_evidence(table, answer)
        combined = question + "\n" + answer
        storage = (re.search(table["readbackPair"]["source"], combined, re.I)
                   and _storage_lookup(table, combined) == "linkedStoreReadback")
        if incoming or storage:
            joined_origin = _GuideOrigin()
            joined_key, joined = _next_step(table, combined, shell=shell, inherited=inherited,
                                            guide_origin=joined_origin, local_selection=local_selection)
            if _complete_check(table, joined) and table["actions"][joined_key]["kind"] != "ask":
                if guide_origin is not None:
                    guide_origin.files.update(joined_origin.files)
                    guide_origin.receivers.update(joined_origin.receivers)
                return joined_key, joined
    if action["kind"] == "ask" and answer is not None:
        reply_source = answer
        if _sensitive(table, answer) or re.search(table["privateWebAddress"], answer, re.I):
            aside = re.sub(table["sensitiveAsideSplit"], "\n", answer, flags=re.I)
            reply_source = "\n".join(c for c in re.split(table["split"], aside, flags=re.I)
                                     if not (_sensitive(table, c) or re.search(table["privateWebAddress"], c, re.I)))
        path_disowned = False
        if key in ("ask_path", "ask_exporter"):
            attribution = table["confirmation"]["attribution"]
            path_lines = [line.strip() for line in reply_source.splitlines() if line.strip()]
            if len(path_lines) > 1 and _matches(table["replies"]["ask_path"][0], path_lines[0]):
                details = path_lines[1:]
                if all(re.search(attribution["reportedForeign"], line, re.I)
                       and re.search(attribution["foreign"], line, re.I) for line in details):
                    reply_source = path_lines[0]
                else:
                    path_disowned = any(re.search(attribution["foreign"], line, re.I) for line in details)
        safe_choice = key in ("ask_exporter", "ask_protocol") and any(
            re.fullmatch(pattern, reply_source.strip(), re.I) for pattern in table["exporterReplies"].values())
        safe_path = key in ("ask_exporter", "ask_path") and _matches(
            table["replies"]["ask_path"][0], reply_source.strip()
        )
        projected = _source_text(table, answer)
        selection = table["applicationSelection"]
        pieces = re.split(f"({table['split']})", projected, flags=re.I)
        reply_runtime = _runtime_names(table, pieces[::2]) & {"Python", "Node"}
        for index in range(0, len(pieces), 2):
            clause = pieces[index]
            if (re.search(table["sensitiveInput"]["credentialBinding"], clause, re.I)
                    and re.search(selection["before"], clause, re.I)
                    and re.search(selection["actor"], clause, re.I)
                    and (reply_runtime == {"Python"} or re.search(r"\bbriefcase\.observe\(", clause, re.I))):
                clause = _python_exporter_call(table, clause)
            pieces[index] = re.sub(table["sensitiveInput"]["credentialBinding"], " ", clause, flags=re.I)
        launch_reply = _original_commands(table, "".join(pieces))
        launches, calls, preflight = _execution_evidence(table, launch_reply, inherited)
        asserted = any(
            re.search(table["executionAssertionSubject"], clause, re.I)
            and not _collect_facts(table, clause).isdisjoint(("console", "memory", "http", "otlp",
                                                              "rejectedWeb", "explicitWeb"))
            for clause in re.split(table["split"], _scoped(table, preprocess(launch_reply)), flags=re.I)
        )
        shell_reply = (shell is not None and not (safe_choice or safe_path)
                       and _shell_matches(table, _scoped(table, question + "\n" + launch_reply))
                       and (re.search(selection["callStart"], launch_reply, re.I)
                            or _shell_matches(table, _scoped(table, launch_reply))))
        safe_launch = (key in ("ask_exporter", "ask_protocol") and
                       (len(launches) == 1 or bool(calls or preflight) or shell_reply
                        or (asserted and not safe_choice)))
        if key == "ask_path" and (launches or calls):
            # The reply must actually resolve the pending file, even when runtime activation is conditional.
            reply_origin = _GuideOrigin()
            resolved, _ = _next_step(table, launch_reply, shell=shell, inherited=inherited, guide_origin=reply_origin)
            safe_launch = resolved in table["fileActions"] and len(reply_origin.files) == 1
        unsafe_reply = ((_sensitive(table, question) and not (safe_choice or safe_path or safe_launch))
                        or any(value in reply_source for value in raw_private))
        if safe_launch and not unsafe_reply:
            # Reuse the first-turn routing path with the accepted original launch as the clarification.
            # The combined session has no pending answer, so this cannot trigger another clarification.
            choice, combined_facts = _next_step(table, question + "\n" + launch_reply, shell=shell, inherited=inherited,
                                                privacy_notes=(*privacy_notes, answer), guide_origin=guide_origin,
                                                local_selection=bool(bound_prompt))
            if table["actions"][choice]["kind"] == "ask":
                choice = table["fallback"]
            return choice, combined_facts
        reply = "" if unsafe_reply else _scoped(table, preprocess(reply_source))
        transitions = table["replies"][key]
        valid = next((step for step in transitions if _matches(step, reply) and
                      ("affirmative" not in step or re.fullmatch(table["exporterReplies"][step["affirmative"]],
                                                                 reply, re.I))), None)
        contextual_reply = action["replyPrefix"] + reply
        reply_entities = _entities(table, contextual_reply)
        reply_id = reply_entities.get(slot["entity"], {}) if slot else {}
        if slot and reply_id.get("value") and "originalEmittedID" in _lookup_evidence(table, reply):
            reply_id.update({"fact": "hasID", "independent": True})
        repeated = not facts.isdisjoint(("sharedInput", "multiple"))
        shared_value = (entities.get("businessTicket") or entities.get("correlation") or {}).get("value")
        valid_id = not slot or (reply_id.get("fact") == slot["fact"]
                                and not (repeated and reply_id.get("value") == shared_value))
        if slot and re.search(table["confirmation"]["attribution"]["sharedIdentifier"], answer, re.I):
            valid_id = False
        if key in ("ask_exporter", "ask_path") and (path_disowned or len(_report_files(table, answer, {})) > 1):
            valid = None
            facts.add("unresolvedPath")
        if key == "ask_path" and valid is None:
            facts.add("pendingPath")
        if slot and (not valid_id or valid is None):
            facts.add("unresolvedOriginal")
        if not reply or re.fullmatch(table["unknown"], reply, re.I) or valid is None or not valid_id:
            key = table["fallback"]
        else:
            if key in ("ask_path", "ask_exporter"):
                shell_path = None
            if guide_origin is not None and key in ("ask_path", "ask_exporter") and safe_path:
                path = reply_entities.get("path", {}).get("value")
                if path:
                    guide_origin.files = {path}
            if guide_origin is not None and slot and valid_id:
                setattr(guide_origin, slot["origin"], reply_id.get("value"))
            entities.update(reply_entities)
            evidence = contextual_reply + "\n" + evidence
            if action.get("artifactSlot") and not valid.get("action"):
                goal_facts = (facts - set(valid.get("drop", []))) | set(valid.get("add", []))
                for choice in table["decisions"]:
                    if (choice.get("resolvesArtifact") and goal_facts.issuperset(choice["all"])
                            and goal_facts.isdisjoint(choice.get("none", []))):
                        return choice["action"], goal_facts
            if key in ("ask_subject", "ask_run") and not valid.get("action"):
                facts.update(_collect_facts(table, _scoped(table, preprocess(projected))))
                facts.update(preflight)
                if len(launches) == 1 or calls or not facts.isdisjoint(("file", "jsonl")):
                    combined, combined_facts = _next_step(table, question + "\n" + launch_reply, shell=shell,
                                                          inherited=inherited, guide_origin=guide_origin)
                    if table["actions"][combined]["kind"] != "ask":
                        return combined, combined_facts
            if valid.get("resumeLocal"):
                local_facts = facts - {"hosted", "requestedHosted", "confirmedHosted"}
                local_action = _select(table, local_facts)
                if (table["actions"][local_action]["kind"] != "ask"
                        and local_action not in (table["fallback"], "hosted")):
                    return local_action, local_facts
            facts.difference_update(valid.get("drop", []))
            facts.update(valid.get("add", []))
            key = valid.get("action") or pending_lookup or _select(table, facts)
            unresolved_path = key in table["requiresPath"] and not (shell_path or entities.get("path", {}).get("value"))
            if table["actions"][key]["kind"] == "ask" or unresolved_path:
                key = table["fallback"]
            if key == "reply":
                facts.update(_collect_facts(table, _source_text(table, reply_source))
                             & {"replyOnStdout", "replyOnStderr"})
    if key == "reply":
        key = _reply_stream(facts)
    return key, facts


def _http_destination(url: str, *, allow_insecure: bool = False) -> bool:
    from urllib.parse import urlsplit

    from briefcase._observe import _check_url
    from briefcase.exporters.http import _is_loopback_host

    try:
        _check_url(url, "destination")
        parts = urlsplit(url)
    except ValueError:
        return False
    return (not any(character.isspace() for character in url)
            and (parts.scheme == "https" or allow_insecure or _is_loopback_host(parts.hostname or "")))


def _node_ipv4(host: str) -> Optional[str]:
    """The WHATWG IPv4 host grammar accepts one to four decimal, octal or hexadecimal parts."""
    from ipaddress import IPv4Address

    labels = host.removesuffix(".").split(".")
    if not re.fullmatch(r"(?:[0-9]+|0[xX][0-9a-fA-F]*)", labels[-1]):
        return host
    if len(labels) > 4:
        return None
    numbers = []
    for label in labels:
        if not re.fullmatch(r"(?:0[xX][0-9a-fA-F]*|0[0-7]*|[1-9][0-9]*)", label):
            return None
        base = 16 if label.lower().startswith("0x") else (8 if label.startswith("0") else 10)
        digits = label[2:] if base == 16 else label
        # A URL cannot represent an IPv4 part larger than 32 bits.
        if len(digits.lstrip("0")) > 12:
            return None
        numbers.append(int(digits.lstrip("0") or "0", base))
    if any(value > 255 for value in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    value = numbers[-1] + sum(number << (8 * (3 - i)) for i, number in enumerate(numbers[:-1]))
    return str(IPv4Address(value))


def _node_endpoint(endpoint: str, *, allow_insecure: bool = True) -> bool:
    """Classify the reported HTTP transport using its normalized host, independently of the URL path/query."""
    from ipaddress import IPv6Address
    from urllib.parse import unquote, urlsplit

    value = endpoint.strip().replace("\t", "").replace("\r", "").replace("\n", "")
    try:
        parts = urlsplit(value.replace("\\", "/"))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        _ = parts.port  # Validate port syntax and range without resolving the name.
        host = unquote(parts.hostname, errors="strict").lower()
        normalized: Optional[str]
        if ":" in parts.hostname:
            if "%" in parts.hostname:
                return False
            normalized = str(IPv6Address(host))
        else:
            if any(ord(char) <= 32 or ord(char) == 127 or char in "#%/:<>?@[\\]^|" for char in host):
                return False
            ascii_host = host.encode("idna").decode("ascii")
            for label in ascii_host.split("."):
                if label.startswith("xn--"):
                    label.encode("ascii").decode("idna")
            normalized = _node_ipv4(ascii_host)
            if normalized is None:
                return False
    except (UnicodeError, ValueError):
        return False
    loopback = normalized in ("localhost", "::1") or bool(re.fullmatch(r"127(?:\.[0-9]{1,3}){3}", normalized))
    return parts.scheme == "https" or allow_insecure or loopback


def _shell_exporter(question: str = "") -> str:
    """Describe only configuration shared by the plausible original runtimes."""
    env = os.environ
    value = env.get("BRIEFCASE_EXPORTER", "").strip()
    node = bool(re.search(r"\b(?:node(?:js)?|npm|npx|preload|javascript|typescript)\b|\.[cm]?js\b", question, re.I))
    python = bool(re.search(r"\b(?:python[23]?|pip)\b|\.py\b", question, re.I))
    if node and re.search(r"\bworker[_ ]threads?\b", question, re.I):
        return "check-launch-config"
    if value.lower().startswith(("http://", "https://")):
        direct = _node_endpoint(value, allow_insecure=False) if node and not python else _http_destination(value)
        return "HTTP" if direct else "check-launch-config"
    if value and value.lower() not in ("otel", "otlp"):
        if value in ("memory", "console"):
            return value
        if value.endswith(".jsonl") and not re.search(r"^[a-z][a-z0-9_.-]+:|[\x00-\x1f\x7f]", value, re.I):
            return value
        return "check-launch-config"
    endpoints = ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
    if not value and not any(env.get(key, "").strip() for key in endpoints):
        return "console"

    from briefcase._observe import check_environment

    protocol = (env.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL") or env.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "")
    node_target = "console" if protocol.strip().lower() == "grpc" else "otlp"
    endpoint = next((env[key].strip() for key in endpoints if env.get(key, "").strip()), "")
    if node_target == "otlp" and endpoint and not _node_endpoint(endpoint):
        node_target = "check-launch-config"
    if node and not python:
        return node_target
    python_target = "otlp"
    if check_environment(env):
        python_target = "check-launch-config"
    elif env.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        python_target = "disabled"
    if python and not node or python_target == node_target:
        return python_target
    return "check-launch-config"


def _confirmation(table: Dict[str, Any], line: str) -> Optional[Dict[str, str]]:
    parts = line.split()
    info = table["confirmation"]
    if len(parts) < 2 or parts[1] not in info["outcomes"].get(parts[0], {}):
        return None
    fields = ("source", "result", "reader", "sourceMatch", "targetMatch", "coverage")
    if len(parts) > len(fields) or any(
        value not in info["observation"][field] for field, value in zip(fields[2:], parts[2:])
    ):
        raise _SessionError("Choose supported observation values in the order shown in --help.")
    return dict(zip(fields, parts))


class _SessionError(ValueError):
    """All messages are public constant diagnostics."""


def _parse_summary_line(line: str, fields_spec: Dict[str, Any], errors: Dict[str, str]) -> Tuple[Dict[str, str], bool]:
    tokens = line.split()[1:]
    if not tokens:
        raise _SessionError(errors["invalid"])
    if len(tokens) == 1 and tokens[0].lower() == "unresolved":
        return {}, True
    if any(token.lower() == "unresolved" for token in tokens):
        raise _SessionError(errors["contradictory"])
    key_map = {
        "reader": "reader",
        "source-match": "sourceMatch",
        "target-match": "targetMatch",
        "count": "observedCount",
        "coverage": "coverage",
    }
    updates: Dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            raise _SessionError(errors["invalid"])
        raw_key, raw_val = token.split("=", 1)
        field_key = key_map.get(raw_key)
        if not field_key or raw_val not in fields_spec[field_key]["options"]:
            raise _SessionError(errors["invalid"])
        if field_key in updates:
            raise _SessionError(errors["duplicate"])
        updates[field_key] = raw_val
    return updates, False


def _session(table, args, turns):
    summary_spec = table["confirmation"]["summary"]
    errors = summary_spec["errors"]
    fields_spec = summary_spec["fields"]
    if getattr(args, "evidence_reply", None):
        raise _SessionError(errors["legacy"])
    if bool(args.source) != bool(args.result):
        raise _SessionError("Confirmation needs both --source and --result.")
    if args.answer and len(args.answer) != 1:
        raise _SessionError("Supply one clarification answer, once.")
    answer = args.answer[0] if args.answer else None
    supplied_exporter = getattr(args, "exporter_answer", None) or []
    if len(supplied_exporter) > 1:
        raise _SessionError("Supply one exporter answer, once.")
    followup = supplied_exporter[0] if supplied_exporter else None
    pair: Optional[Dict[str, Any]] = None
    options = {"reader": args.reader, "sourceMatch": args.source_match,
               "targetMatch": args.target_match, "coverage": args.coverage}
    if any(options.values()) and not args.source:
        raise _SessionError("An observation needs both --source and --result.")
    if args.source:
        if (len(args.source) != 1 or len(args.result) != 1
                or args.result[0] not in table["confirmation"]["outcomes"].get(args.source[0], {})):
            raise _SessionError("Choose exactly one supported source and one observed result. See --help.")
        pair = {"source": args.source[0], "result": args.result[0]}
        for option, values in options.items():
            if values:
                if len(values) != 1 or values[0] not in table["confirmation"]["observation"][option]:
                    raise _SessionError("Choose one supported value for each observation field. See --help.")
                pair[option] = values[0]
    lines = ([args.question] if args.question is not None else []) + [line for line in turns if line.strip()]
    for line in lines:
        if re.match(r"^evidence(?:\s|$)", line, re.I):
            raise _SessionError(errors["legacy"])
    if len(lines) >= 2 and lines[-1].strip().lower() in ("yes", "no", "unsure") and (
        pair or _confirmation(table, lines[-2])
    ):
        raise _SessionError(errors["legacy"])
    summary_indices = [i for i, line in enumerate(lines) if re.match(r"^summary(?:\s|$)", line, re.I)]
    if len(summary_indices) > 1:
        raise _SessionError(errors["duplicate"])
    line_updates: Dict[str, str] = {}
    line_unresolved = False
    if summary_indices:
        if summary_indices[0] != len(lines) - 1:
            raise _SessionError(errors["invalid"])
        line_updates, line_unresolved = _parse_summary_line(lines.pop(), fields_spec, errors)
    flag_updates: Dict[str, str] = {}
    flag_map = (
        ("reader", getattr(args, "summary_reader", None)),
        ("sourceMatch", getattr(args, "summary_source_match", None)),
        ("targetMatch", getattr(args, "summary_target_match", None)),
        ("observedCount", getattr(args, "summary_count", None)),
        ("coverage", getattr(args, "summary_coverage", None)),
    )
    for field_key, values in flag_map:
        if values:
            if len(values) > 1:
                raise _SessionError(errors["duplicate"])
            if values[0] not in fields_spec[field_key]["options"]:
                raise _SessionError(errors["invalid"])
            flag_updates[field_key] = values[0]
    flag_unresolved = bool(getattr(args, "leave_unresolved", False))
    has_updates = bool(flag_updates or line_updates)
    has_unresolved = flag_unresolved or line_unresolved
    if has_updates and has_unresolved:
        raise _SessionError(errors["contradictory"])
    if flag_unresolved and line_unresolved:
        raise _SessionError(errors["duplicate"])
    for key in set(flag_updates) & set(line_updates):
        if flag_updates[key] != line_updates[key]:
            raise _SessionError(errors["contradictory"])
        raise _SessionError(errors["duplicate"])
    summary_submission: Optional[Dict[str, Any]] = None
    if has_unresolved:
        summary_submission = {"unresolved": True}
    elif has_updates:
        summary_submission = {**flag_updates, **line_updates}
    reports = [(index, item) for index, line in enumerate(lines) if (item := _confirmation(table, line))]
    if ((answer and _confirmation(table, answer)) or
            (reports and (pair or len(reports) != 1 or reports[0][0] != len(lines) - 1))):
        raise _SessionError("Supply one source and result together, once, at the end of the session.")
    if reports:
        pair = reports[0][1]
        lines.pop()
    if summary_submission is not None:
        if args.static or not pair:
            raise _SessionError(errors["unsolicited"])
        if "coverage" in summary_submission and pair["source"] != "jsonl" and pair["result"] != "no-match":
            raise _SessionError(errors["invalid"])
        pair["summary"] = summary_submission
    replies = iter(lines[1:])
    if answer is None:
        answer = next(replies, None)
    if followup is None:
        followup = next(replies, None)
    if next(replies, None) is not None:
        raise _SessionError("Supply one clarification answer, once.")
    return (lines[0] if lines else ""), answer, pair, followup


def cmd_record_help(args, store, engine, stack) -> int:
    try:
        return _guide_session(args)
    except _SessionError as error:
        print(str(error), file=sys.stderr)
        return 2


def _session_environment(table, question):
    launch = _scoped(table, _original_commands(table, _source_text(table, question)))
    runtime = " ".join(_runtime_names(table, re.split(table["split"], launch, flags=re.I)))
    shell = _shell_exporter(runtime) if _shell_matches(table, launch) else None
    inherited = None
    if shell is not None:
        # Node overlays command assignments on the launch environment. Only exporter vocabulary is needed here.
        inherited = {}
        auto_flag = os.environ.get("BRIEFCASE_AUTO", "").strip().lower()
        if auto_flag in ("0", "false", "1", "true"):
            inherited["BRIEFCASE_AUTO"] = auto_flag
        options = _node_register(table["inlineNode"], " " + os.environ.get("NODE_OPTIONS", ""), options=True)
        if options:
            inherited["REGISTER_FROM_NODE_OPTIONS"] = options
        for key in ("OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"):
            protocol = os.environ.get(key, "")
            if protocol:
                inherited[key] = protocol.strip().lower() or "unspecified"
        for key in table["inlineNode"]["endpoints"]:
            if os.environ.get(key):
                inherited[key] = os.environ[key]
        for key in ("OTEL_SDK_DISABLED", "BRIEFCASE_AUTO_SKIP", "BRIEFCASE_CAPTURE_CONTENT", "BRIEFCASE_AUTO_DEDUPE"):
            if key in os.environ:
                inherited[key] = os.environ[key]
        choice = os.environ.get("BRIEFCASE_EXPORTER", "").strip()
        if choice:
            inherited["BRIEFCASE_EXPORTER"] = choice
    return shell, inherited


def _verify_local_file(table, args):
    from briefcase.cli._record_file import verify

    incompatible = ("static", "answer", "exporter_answer", "source", "result", "reader", "source_match", "target_match",
                    "coverage", "evidence_reply", "summary_reader", "summary_source_match",
                    "summary_target_match", "summary_count", "summary_coverage", "leave_unresolved")
    if (len(args.verify_jsonl) != 1 or args.question is not None
            or any(getattr(args, opt, None) for opt in incompatible)):
        raise _SessionError("Invalid record-help arguments. See record-help --help.")
    spec = table["localFileCheck"]
    limit = spec["limits"]["lineBytes"]
    original_id = ""
    try:
        if sys.stdin.isatty():
            import getpass
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                original_id = getpass.getpass("Original decision ID (input hidden): ")
        else:
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            raw = stream.readline(limit + 3)
            line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            if line.endswith("\n"):
                line = line[:-1].removesuffix("\r")
            if not stream.read(1):
                original_id = line
        if not original_id or len(original_id.encode("utf-8")) > limit:
            raise ValueError
    except (EOFError, OSError, UnicodeError, ValueError, Warning):
        print(spec["actions"]["file_check_incomplete"])
        return 1
    result = verify(args.verify_jsonl[0], original_id, spec["limits"])
    print(spec["actions"][result])
    return int(result == "file_check_incomplete")


def _queued_terminal_lines(stream):
    """Collect input already submitted to an otherwise complete flag invocation."""
    if stream.seekable():
        return stream.read().splitlines()
    if os.name == "nt":
        import msvcrt

        chars = []
        while msvcrt.kbhit():
            chars.append(msvcrt.getwch())
        return "".join(chars).splitlines()

    import select

    # Read from the descriptor before any buffered stdin reads. In canonical
    # mode even a partially typed line stays in the terminal until submitted.
    fd = stream.fileno()
    chunks = []
    while select.select([fd], [], [], 0)[0]:
        chunk = os.read(fd, 8192)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode(stream.encoding or "utf-8", errors="replace").splitlines()


def _guide_session(args) -> int:
    table = json.loads(_TABLE.read_text(encoding="utf-8"))
    if getattr(args, "verify_jsonl", None):
        return _verify_local_file(table, args)
    interactive = _ux.is_interactive() and sys.stdin.isatty()
    turns: List[str] = []

    eof = False
    eof_hint = "Ctrl+Z then Enter" if os.name == "nt" else "Ctrl+D"

    def read_turn(prompt: str):
        nonlocal eof
        if eof:
            return _session(table, args, turns)
        print(prompt, end="", flush=True)
        for raw in sys.stdin:
            line = raw.strip()
            if line:
                turns.append(line)
                break
        else:
            eof = True
        return _session(table, args, turns)

    def finish_report():
        nonlocal eof
        if interactive and not eof:
            print(f"Press {eof_hint} on an empty line to finish this report: ", end="", flush=True)
            turns.extend(line.strip() for line in sys.stdin if line.strip())
            eof = True
        return _session(table, args, turns)

    if not sys.stdin.isatty():
        try:
            turns = sys.stdin.read().splitlines()
        except OSError:
            pass
    question, answer, confirmation, followup = _session(table, args, turns)
    if followup is not None and (not question or args.static):
        raise _SessionError("Supply a follow-up only when the selected local record needs clarification.")
    if not args.static and interactive and not question and not confirmation:
        question, answer, confirmation, followup = read_turn(
            "What are you trying to find, and what do you know about the original run? "
        )
    if args.static or (not question and not confirmation):
        print(table["guide"])
        return 0
    shell, inherited = _session_environment(table, question)
    key, text = route(table, question, None, shell, inherited)

    def validate_supplied_answer(action, supplied, report):
        if supplied is None or table["actions"][action]["kind"] == "ask" or action == "query_storage":
            return
        # A piped source observation may include the reader's written account of
        # the requested search. A clarification flag cannot add an unsolicited turn.
        if (not args.answer and report and action in table["confirmation"]["requestedSearch"]
                and table["confirmation"]["next"][action] == report["source"]):
            return
        raise _SessionError("Supply a clarification answer only when the guide asks for one.")

    initial_key = key
    validate_supplied_answer(initial_key, answer, confirmation)

    def show_action(action, message):
        print(message, flush=True)
        options = table["actions"][action].get("answerOptions")
        if options:
            labels = [option["label"] for option in options] + [table["intentPolicy"]["unsureLabel"]]
            for index, label in enumerate(labels, start=1):
                print(f"  {index}. {label}", flush=True)
            print(table["intentPolicy"]["cliChoiceHelp"], flush=True)
        if action in table["localFileCheck"]["eligibleActions"]:
            print(table["localFileCheck"]["cliDiscovery"], flush=True)

    def show_summary(candidate: Dict[str, Optional[str]]) -> None:
        summary_spec = table["confirmation"]["summary"]
        print(summary_spec["cliHeader"], flush=True)
        for field_key, value in candidate.items():
            field_info = summary_spec["fields"][field_key]
            rendered = field_info["options"][value] if value else summary_spec["unconfirmed"]
            print(f"  {field_info['shortLabel']}: {rendered}", flush=True)
        print(summary_spec["cliHelp"], flush=True)

    def check_summary_allowed(conf: Optional[Dict[str, Any]]) -> None:
        if conf and "summary" in conf:
            base = {k: v for k, v in conf.items() if k != "summary"}
            base_action, _ = route(table, question, answer, shell, inherited, base, tuple(turns), followup=followup)
            if base_action != "review_summary":
                raise _SessionError(table["confirmation"]["summary"]["errors"]["unsolicited"])

    if not confirmation and not args.answer and table["actions"][key]["kind"] == "ask":
        show_action(key, text)
        if answer is None and followup is None:
            if not interactive:
                return 0
            prompt = "> " if table["actions"][key].get("answerOptions") else "Answer (or unknown): "
            question, answer, confirmation, followup = read_turn(prompt)
    if answer is not None and table["actions"][key].get("answerOptions"):
        if sys.stdin.isatty() and not eof:
            queued = _queued_terminal_lines(sys.stdin)
            if queued:
                turns.extend(line for line in queued if line.strip())
                question, answer, confirmation, followup = _session(table, args, turns)
        selected, instruction = route(table, question, answer, shell, inherited)
        can_answer = followup is not None or (interactive and not eof and not confirmation)
        if (table["actions"][selected]["kind"] == "ask"
                and _ordinary_followup(table, selected) and can_answer):
            show_action(selected, instruction)
            if followup is None:
                question, answer, confirmation, followup = read_turn("Answer (or unknown): ")
                if followup is not None and not eof:
                    turns.extend(line for line in _queued_terminal_lines(sys.stdin) if line.strip())
                    question, answer, confirmation, followup = _session(table, args, turns)
    if answer is not None and table["actions"][key]["kind"] == "ask" and not table["actions"][key].get("answerOptions"):
        shell, inherited = _session_environment(table, question + "\n" + answer)
    check_summary_allowed(confirmation)
    key, text = route(table, question, answer, shell, inherited, confirmation, tuple(turns), followup=followup)
    prompted = not confirmation and interactive and not eof and key in table["confirmation"]["next"]
    previous_key = key
    if prompted:
        show_action(key, text)
        print(table["confirmation"]["instruction"])
        question, answer, confirmation, followup = read_turn(f"Report your lookup or end input ({eof_hint}): ")
        if answer and not confirmation and not eof and turns[-1].strip():
            if initial_key not in table["confirmation"]["requestedSearch"]:
                validate_supplied_answer(initial_key, answer, None)
            applied, instruction = route(table, question, answer, shell, inherited, followup=followup)
            if applied != previous_key:
                show_action(applied, instruction)
                previous_key = applied
            question, answer, confirmation, followup = read_turn(f"Confirm what you found or end input ({eof_hint}): ")
        validate_supplied_answer(initial_key, answer, confirmation)
        check_summary_allowed(confirmation)
        key, text = route(table, question, answer, shell, inherited, confirmation, tuple(turns), followup=followup)
    if sys.stdin.isatty() and confirmation and not turns and not (interactive and key == "review_summary"):
        queued = _queued_terminal_lines(sys.stdin)
        if queued:
            turns.extend(queued)
            question, answer, confirmation, followup = _session(table, args, turns)
            shell, inherited = _session_environment(table, question)
            initial_key = route(table, question, None, shell, inherited)[0]
            validate_supplied_answer(initial_key, answer, confirmation)
            initial = table["actions"][initial_key]
            if answer and initial["kind"] == "ask" and not initial.get("answerOptions"):
                shell, inherited = _session_environment(table, question + "\n" + answer)
            check_summary_allowed(confirmation)
            key, text = route(table, question, answer, shell, inherited, confirmation, tuple(turns), followup=followup)
            # A completed flag invocation consumes submitted input without
            # waiting for a second end-of-input gesture.
            eof = key != "review_summary"
    summary_prompted = False
    if interactive and confirmation and (turns or key == "review_summary"):
        if key == "review_summary" and not eof:
            show_action(key, text)
            candidate = lookup_summary(table, question, answer, shell, inherited, confirmation,
                                       tuple(turns), followup=followup)
            if candidate is not None:
                show_summary(candidate)
            summary_prompted = True
            print(table["confirmation"]["summary"]["cliPrompt"].format(eof_hint=eof_hint), end="", flush=True)
            raw = sys.stdin.readline()
            if raw:
                value = raw.strip()
                if value:
                    turns.append(value)
                else:
                    eof = True
            else:
                eof = True
        question, answer, confirmation, followup = finish_report()
        check_summary_allowed(confirmation)
        key, text = route(table, question, answer, shell, inherited, confirmation, tuple(turns), followup=followup)
    if (not prompted or confirmation or key != previous_key) and not (summary_prompted and key == "review_summary"):
        show_action(key, text)
        if key == "review_summary":
            candidate = lookup_summary(table, question, answer, shell, inherited, confirmation,
                                       tuple(turns), followup=followup)
            if candidate is not None:
                show_summary(candidate)
    if not prompted and key in table["confirmation"]["next"]:
        print(table["confirmation"]["instruction"])
    if key == table["fallback"]:
        print("\n" + table["guide"])
    elif key in ("fresh", "future", "memory_lost"):
        print("Open the example with: briefcase-ai record-help --static")
    return 0
