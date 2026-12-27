# Previous-edition notes (written before building, 27 Dec 2026)

No earlier perps-week edition exists to study, so these notes come from this
entrant's verified predicted.gg races of 22–23 Dec 2026 and RULES.txt; no
leaderboard data is invented. Crypto-race-02 paid $1.40 and stocks-race-01
paid $2.00, while crypto-race-01 finished rank 35/1,101 and was not paid.
MPPM at gamma=10 over daily UTC splits punishes variance roughly five times
harder than it rewards mean return, so this bot keeps gross at or below
0.6x equity, banks a small daily gain and then sits flat, and treats a flat
day (exactly par) as better than a forced trade. The old bots also died on
unretried HTTP errors and VM restarts, so every call here retries with
backoff, ambiguous orders are reconciled against the server order list
before any retry, and state plus the order counter persist atomically.
