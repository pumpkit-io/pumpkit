# The AI app gathers the Reply context, and Pumpkit only writes Replies

A good Reply depends on more than the Original post's text: its images and video, the post it quotes, and the thread above it. Fetching all of that from X costs Pumpkit money on every call, through twitterapi.io or X's API, and understanding media costs a vision model on top. Pumpkit's Users mostly reach it through AI apps that can already read web pages and look at images on the User's own subscription. So Pumpkit never fetches anything about an Original post. The User's AI app gathers the Reply context and passes it to an MCP tool, and Pumpkit writes five Replies from it, around the User's Positioning. Replies exist only in the MCP server for now.

## Rules

- The tool takes the Reply context as fields, not as a link. The Original post's text and author are required, and media descriptions, the quoted post, the thread above it and the User's own take are optional fields. Each field's description tells the AI app what to fetch or look at. The server instructions and the tool description give the research steps: open the post, look at every image and video, read the quoted post and the thread above it. Pumpkit never receives a URL to fetch, so this adds no SSRF surface.
- One call writes five Replies, each taking a different approach, in one structured model call, then the scrub and one humanizer call over all five. It answers synchronously: nothing runs in the background and nothing is polled.
- Pumpkit stores neither the Reply context nor the Replies, only a record of the call (the User, when it ran, whether it succeeded, the models used and their usage) so it can count Generations and the hourly limit. The Reply context is about someone else's post, and the User has nothing to come back to, since their AI app already holds the Replies.
- A successful call uses one Generation, and a call that writes nothing uses none. The tool needs a subscription and a Positioning, as planning does.
- A Reply is a single X post the User publishes on X themselves. It has no First reply and no Media. Pumpkit's writing never adds a link, a hashtag or an @mention to it, and ADR 0032's rules on asks X labels as spam apply. Each Reply comes back with its Reach warnings.
- There is no Feedback on a Reply. To get different Replies, the AI app calls the tool again with the same Reply context and a take that says what to change.

## Considered Options

- **Take a link and fetch the post on Pumpkit's side.** It would give every User the same quality, but Pumpkit would pay for every fetch and every image it reads, with no limit beyond the Allowance, for work the User's AI app already does for free.
- **Store Replies as Posts, so they can be scheduled and published.** It would bring History, Feedback and publishing. It would also need the Original post's X id and a reply-publishing path, and replies posted through X's API may be restricted. We can add publishing later as its own feature.
- **Write Replies in the background, as Posts are (ADR 0026).** A Reply is short and needs no sketch pipeline, so one call finishes well within an MCP tool call's time, and polling would add round trips for nothing.
