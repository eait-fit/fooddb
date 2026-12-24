# dv-198 — eait-fit/fooddb#202 (groups, built) + #200 watcher

## #202 status — BUILT, 4 stacked PRs open

Dry run reported (issue comment-8003676812 + REPORT tell 01MAJ1YB37H8V7EX3X0PBA693D):
- 160,011 blocks>1 → 67,222 groups covering 156,582 records (mean 2.33).
- Clique rule splits nutrient variants (Heinz ketchup 38+26, Red Bull 26+25).
- Blind second agent labelled the 100-group sample (/tmp/dv202_groups100.txt):
  100/100 same, 3 borderline still same; my pass 100/100 → 100% agreement.

PRs (stacked, each base = previous branch):
- #203 dv-202-1 → main: model — migration 0027 (product_group + product.group_id +
  merge_log kinds group/ungroup), groups.py create/decide/ungroup, cannot_link check.
- #204 dv-202-2 → dv-202-1: the rule — candidate_sets clique logic, sync() incremental
  (never re-proposes refused/undone), match_products queues group_products,
  `fooddb run groups --dry` = the prod dry run. 19 tests.
- #205 dv-202-3 → dv-202-2: search fold (by_name + stems; barcode/record paths exact).
- #206 dv-202-4 → dv-202-3: /admin/product-group list (found/waiting/refused/undone,
  ungroup + accept/refuse), merge log renamed "Merge & group log" w/ 4-kind filter.

Scratch: /tmp/dv202_* (catalogue csv, measure/dryrun scripts, label sheets),
/var/tmp/dv202.duckdb. Prod pull was read-only; no prod writes anywhere.

## #200 status

PR #201 open at 79df0d1. entrepot.recherche.data.gouv.fr 503 "Maintenance en cours"
~18h+; kept watcher pid 2256533 polls 30min×24h → auto-runs real fetch + counts into
/tmp/dv200_fetch.log when the site returns. Corroboration on PR (comment-8003241234):
FR xlsx DOI 10.57745/RPWYZD, ENG twin exists, datafile ids known, ~3,341 foods.

## 18:53Z — head 233e1c6 (dv-202-4)
- test_db fix on dv-202-2 (drain order now includes group_products), merged forward
  to -3/-4, all pushed.
- Nightly `group_products` cron 02:00 added on dv-202-2 + schedule test (coordinator
  GO 18:21: "one job stoppable/resumable/undone + a nightly run when nutrients change").
- Full suite still owed at head — HOLD (no tests on kir until ~19:00Z), then run.
- Full suite at head: 425 passed in 321s. Heads: -1 <same>, -2 ce85e6f, -3 2e7e4f5, -4 233e1c6.

## 19:30Z — FOODDB__BACKEND__GROUPS switch added (coordinator ACK)
- One env, off by default: match queues no group task, no 02:00 nightly is
  registered, a queued task re-checks at run time. Dry sync still counts.
- On dv-202-2 (f440780) + env.example/compose passthrough + 2 switch tests;
  merged forward. Suite 426/426 at head e145b17.

## 20:10Z — o-rv203 FIX round done, READY re-sent
- abba0ee on dv-202-1: AlreadyGrouped/RefusedSet errors, resolve.canonical on
  members, scoped ungroup clear, split undoes the group, downgrade deletes
  group rows, architecture.md updated. 14 model tests.
- 3a70014 on dv-202-2: sync ungroups stale before create + blocked_live skip.
- Merged to -3 fb1ea93 / -4 f477907; suite 432/432 at head. READY to o-rv203
  + coordinator (msg.sent both).

## 20:45Z — o-rv203 round-2 findings fixed (reader retired)
- 80aaa9f on dv-202-1: match.run undoes groups spanning cannot_link pairs in
  the merge txn; groups._undo shared with review.split. _require_free locks
  all member rows then reads status in a 2nd statement (stale join cols).
- 2 new tests; suite 434/434 at tip. Heads: -1 80aaa9f, -2 72411f5,
  -3 27ed82d, -4 8565523. READY → coordinator (o-rv203 retired mid-review;
  coordinator starts a new reader).

## 21:25Z — #203 round 3 (locks before checks) done
- 82a39c0 on dv-202-1: named-id locks → resolve → _require_free → checks, in
  create and decide-accept. New race test. #204-206 audited clean.
- Suite 435/435 at tip. Heads: -1 82a39c0, -2 1be6158, -3 15bc045, -4 cbb1dc5.
- READY → coordinator (msg.sent). New reader checks only this change.

## fooddb#202 — product groups (stack #203–#206)
- #203 (model) MERGED into main at 61674d8e after 3 review rounds by o-rv203.
- Round-4 notes (GO 01MAJD3ME8PDV8APXKNCASQ7SS): sync catch widened on dv-202-2 (b9d93c2);
  admin _decide catch widened on dv-202-4 (ccdce76). Suite: 437/437 at tip.
- Heads: -2 f8de038, -3 7925be4, -4 pending. READY for #204 sent to coordinator.

## 22:00Z — #204 o-rv204 round 1 (8 findings) done
- 'reverted' status for job undos (migration 0028); human refused/undone blocks >=2-member
  overlap in sync candidates AND create/decide (rules only). Live llm/admin members claimed.
- ungroup/decide: product locks in id order, then group row, status re-read; sync counts
  raced NotAccepted. Groups workdir own prefix fooddb-groups-*. Partial idx decided members.
- Suite 443/443. Heads: -2 52cc417, -3 94d130d, -4 2c5c6b5. READY → coordinator (queued).

## 23:05Z — #204 o-rv204 round 2 (6 findings) done
- Closed sets become forbidden pairs inside candidate_sets (rest of block still groups).
- split's undo is 'reverted' (human=False). Decided sets resolve through merges.
- split/match.run lock all touched products (merge set + group members) before first write;
  decide locks named+resolved in one statement pre-group-lock. Partial idx on id not array.
- Suite 448/448. Heads: -2 0f16274, -3 d6cfe9e, -4 3502168. READY → coordinator queued.

## 23:44Z — #204 o-rv204 round 3 + main merge (#210)
- Kept-id forbids vs earlier kept ids only (transitive drop fixed); create locks named+resolved
  in one statement (same as decide); _decided_sets returns (gid, resolved-set) via one canonical.
- blocked_decided stat counts rules sets refused on a decided overlap.
- #210 landed mid-review: migration re-chained 0028→0030 off 0029; architecture lists 30.
- Both dev DBs stamped to 0030 in fooddb_schema_version (objects already present).
- Focused suites 210/210 at tip. Heads: -2 6b32da8, -3 11ff140, -4 d32aa02. READY → coordinator.

## 00:20Z — #204 merged (c9292c05); #205 READY
- main merged into -3 (test_groups conflict: kept the search-fold test). 0030 docstring
  fixed (o-rv204 minor); transitive-drop edge filed as #212.
- 63/63 groups+admin+migrations. Heads: -3 77aee79, -4 5e08fbc. READY → coordinator.

## 01:00Z — #205 o-rv205 round 1 (4 findings) done
- Ascending id tie-breaks: food.id in both best() cuts, product_id in _folded's distinct_on
  (stable rep) and in the final order_by (ungrouped ties keep ascending order).
- Deep-cut retry: page() closure in by_name and _by_stems doubles the cut while a folded
  page returns < limit and the folded count is still growing (group > cut starved it).
- 5 new tests: tie order, limit-stable entry, group > cut page, stems fallback fold,
  country pick. architecture.md fold note + PR body Gates line corrected.
- test_groups 50/50, test_db 113/113. Heads: -3 aa5a3c6, -4 35e7547. READY → coordinator.

## 01:35Z — #205 o-rv205 round 2 (3 findings) done
- Cuts tie-break on food.c.product_id (was food.id text) — stable entry when ties exceed cut.
- Branch flag `br` per candidate; page query returns pids + any-branch-full in one statement;
  retry loop continues only while a branch fills the cut (fixes both 4x-search and
  group-of-130 give-up). New _rows seam; core-index test spies on it now.
- Group test bumped to 130 (>2x cut); inverted record/product-id tie test + stmt-count test.
- test_groups 52/52, test_db 113/113. Heads: -3 400075d, -4 b7b6cc6. READY → coordinator.

## 03:20Z — #206 READY (last of the #202 stack)
- main merged clean (base already main). Screenshots taken on demo rows:
  shots/product-group-list-390.png + -1440.png (local files, paths in PR body).
- admin.css: filter sidebar stacks under the list below md (stock sqladmin pinned it
  at 300px nowrap — crushed the table at 390).
- test_admin+test_groups 71/71 at 2838f7c. READY → coordinator. Job stays OFF.
