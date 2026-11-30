# Peer discovery and seed lists

A node dials the peers you give it (`--peer`, `--peer-file`) and nothing else.
`--discover` is the one exception, and it is **off by default**: it lets the node
pull its peer set from JSON seed documents instead of a hand-written list. This
page covers how to run it, what a seed document looks like, and what the bundled
list does and does not promise.

Normative details are in `PROTOCOL.md` §14.4; `THREAT_MODEL.md` §4 lists the
attacks the dialer is built against.

## Turning it on

```console
sccp node run --network testnet --discover
```

With no `--seed` and no `--seed-file`, discovery reads the release's own
`data/seeds.json`. To name seeds yourself:

```console
sccp node run --network testnet --discover \
  --seed https://node-a.example.org \
  --seed https://node-b.example.org
```

`--seed` and `--seed-file` may be combined, and `--seed-file` may be repeated:

```console
sccp node run --network testnet --discover \
  --seed-file /etc/sccp/seeds-ours.json \
  --seed-file /etc/sccp/seeds-community.json
```

The lists are **unioned** (`--seed` values first, then each file in the order it
was given, de-duplicated). At startup the node prints one line per list with its
publisher and network, and warns when a list carries no `publisher` field.

`--discover-seconds` (default 300) is the gap between rounds. Each round resolves
every seed again, so a node whose seeds moved is followed, and a name that now
answers with a private address is dropped rather than dialled.

## What a seed document is

```json
{
  "format": 1,
  "network": "testnet",
  "publisher": "who wrote this list",
  "updated": 1796000000,
  "peers": ["https://node-a.example.org", "https://node-b.example.org"]
}
```

- `format` must be the integer `1`; anything else is refused.
- `network` must be `"*"` or the network id of the node reading it. A list for
  another network is an error, because silently ignoring it hides a misconfigured
  deployment.
- `publisher` (optional, at most 256 characters) is who wrote the list. It is
  shown in logs and in the error a wrong-network list produces. It is **not**
  authenticated and nothing is decided from it -- every URL in every list is
  vetted the same way.
- `updated` (optional, Unix seconds) is when the list was last edited, so an
  operator can see a stale file at a glance.
- `peers` is a list of https base URLs, at most 32. A plain list of URLs is also
  accepted (it means `network: "*"` and no publisher), which is what an older
  list looks like.

The file may be at most 64 KiB. Every URL goes through `validate_peer_url`, so a
literal private address is refused before any DNS lookup happens.

## What the bundled list is

`data/seeds.json` is published by this project and **curated by one party**. It is
a bootstrap, not a directory, and it is one administrative domain: if that
publisher is wrong, unreachable, or hostile, a node that trusts only that list has
one answer to a question that should have several. That is exactly why
`--seed-file` is repeatable.

If you run a node you care about:

1. Write your own list (`publisher` = you) with peers you have checked, and pass
   it with `--seed-file` *before* any third-party list.
2. Add an independent publisher's list when one exists, rather than trusting a
   single curator.
3. Prefer `--peer-file` over discovery for a fixed fleet: a static list is
   reviewable with `grep`, and discovery is for a node that has no list yet.

There is no signature on a seed document in v1. A signature would only move the
question to "whose key do I trust", and a node already re-verifies everything a
peer sends; the practical control is to read the list you install.

## Publishing your own list

Publish it anywhere a stable HTTPS URL can serve it, and tell your operators the
URL and its SHA-256, so they can pin what they install:

```console
sha256sum seeds.json
```

Keep it short (a handful of your own peers), keep `updated` current, and do not
list peers you have not verified yourself: a seed list is a recommendation, and
an operator's only defence is that the recommendations they read are honest.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `--seed/--seed-file only apply with --discover` | The flag was given alone | Add `--discover`, or drop the seed flags and use `--peer` |
| `--discover needs at least one seed` | The list loaded but named no peers | Add peers to the file, or pass `--seed` |
| `seed list is for 'testnet' (published by X), this node is 'devnet'` | A list for another network | Use the right file, or fix `network` |
| `discovery: no seed answered; keeping the static peers` | Every seed failed vetting or DNS | Check the URLs and your resolver; static peers keep the node running |
| `unknown seed list format 2` | A newer document read by an older node | Upgrade, or ask the publisher for `format: 1` |

Discovery never changes consensus: a node that never passes `--discover` behaves
exactly as it did before the flag existed, and a node that does still validates
every block, proof and transaction it receives.
