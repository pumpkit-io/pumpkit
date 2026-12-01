---
status: accepted
---

# Analytics run without a consent banner: nothing on the device, product events from the server

ADR 0009 loaded PostHog only after a visitor accepted a consent banner. A banner that offers Reject as plainly as Accept, as Italian rules require, is mostly refused, so the funnel from the landing page to a paid Subscription measured a small, self-selected slice of visitors. Pumpkit drops the banner and collects only what needs no consent: the browser stores nothing on the device, and the steps that matter after sign-up are sent by the backend under legitimate interest. This supersedes ADR 0009.

## The browser

PostHog in the browser keeps its state in memory only: no cookies, no local storage, no session recordings. A visitor gets a new anonymous ID on every page load. Once signed in, the page identifies the person by the User ID alone; email and name are not sent. Client IP addresses are not kept: location is derived from them and the address dropped, or, if PostHog can't do that, discarded outright.

Storing nothing on the device keeps the browser outside the ePrivacy consent rule. Discarding the IP and sending no identity beyond the User ID meet the Italian data protection authority's conditions for analytics treated like technical cookies.

## Joining the visitor to the User

"Continue with X" leaves the page, and the in-memory ID would be lost. The browser passes its anonymous ID to the backend when X sign-in starts, the backend keeps it with that sign-in attempt, and when the callback creates the User, the backend tells PostHog that the anonymous ID and the User ID are one person. A visitor's path from the landing page to a paid Subscription is one person in PostHog. A visitor who reloads or opens a new tab before signing up starts a new anonymous ID, and only the page load that signed in is joined.

## The server

The backend sends the events whose truth only it sees, or that AI apps reach without the web app: a new User signing up, saving their Positioning, a Post's first Version, a Scheduled post being created, a Trial starting and a Subscription's first payment, keyed by User ID. The legal basis is legitimate interest in measuring Pumpkit's own product, stated in the Privacy Policy, and a User may object.

## Considered Options

- **Keep the banner (ADR 0009).** Lawful, but the funnel it measures is the minority that accepts.
- **Cookieless browser analytics, joined to Users only in aggregate.** Counts every visitor, but the anonymous top of the funnel and the signed-in Users stay two populations, so no person can be followed from the landing page to payment.
- **Persistent browser identity without consent.** Joins reloads and returning visitors too, but storing an ID on the device needs consent.

## Consequences

Session recordings are gone until Pumpkit asks for opt-in consent for them. Self-hosters who configure PostHog get the same behaviour and state the same legitimate interest in their own Privacy Policy.
