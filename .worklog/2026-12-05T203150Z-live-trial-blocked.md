# Try the plugin live

**Their words:**

> I have logged in try now

**What I did:**

I checked the login: `claude auth status` now says `loggedIn: true`, using an OAuth token on Claude Code 2.1.337.
I made a throw-away project in `/tmp` and ran Claude Code with only the plugin loaded. The model call failed with "Credit balance is too low".
I repeated it with `haiku` and `sonnet`, with and without the plugin: every model call fails the same way.
I checked the account fields in the local Claude config: the org has no seat tier, no trial dates and extra usage turned off, which fits an API account with no credit rather than a Pro/Max subscription.
I found that the plugin's hooks ran anyway on the failed call: the two rules from the test prompt were captured with their reasons, path scope and expiry, and re-running the pre-tool hook on that store blocks an edit under `src/pages/checkout/` while staying silent for `src/lib/`.
I changed no plugin files.

**Files changed:**

none

**Where it stands:**

Blocked on the account, not the plugin. A live model session cannot start until the account has credit or a Claude Pro/Max subscription login; the hook plumbing is confirmed working on a real Claude Code invocation. The three-session trial and the demo video still need that.
