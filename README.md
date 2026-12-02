# Bonsai Leben One · International event calendar

The [current manifest](https://raw.githubusercontent.com/smithersen-pixel/bonsai-event-catalog/feed/catalog/current.json) points to a versioned catalog with a byte size and SHA-256 digest. The [source health report](https://raw.githubusercontent.com/smithersen-pixel/bonsai-event-catalog/feed/catalog/source-health.json) lists source alerts and coverage of the target markets. A country can have monitored organizers without a confirmed upcoming event.

The main branch contains the public source registry, verified event facts, publication tests and publisher. The feed branch holds published JSON. Organizer links, venue dates and observation times accompany individual records. Geographic data attribution is included in assets/events. The app's private source and individual collections are never part of this repository.

The owner's publisher checks for updates once daily on Windows. The previous valid feed remains available while the computer is offline. A separate optional GitHub workflow can publish the same manifest when the repository owner enables EVENTS_CLOUD_PUBLISH and a runner is available. The publisher preserves last-good records on technical source failures and requires factual review when organizers change a monitored page.

