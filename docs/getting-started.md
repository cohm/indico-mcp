---
icon: lucide/play
---

# Getting started

--8<-- "README.md:installation"

--8<-- "README.md:quick-start"

## First calls

Agents call the tools for you, but it helps to know what a request looks like.
These are the calls an agent typically makes, written as Python-style calls with
the tool's arguments; see the [tools reference](tools.md) for every argument and
real output.

```python
# Whose token is in use, and does Indico accept it?
whoami()

# Events in the next month (default instance)
search_category_events(from_date="2025-04-01", to_date="2025-04-30")

# Events in a specific category on CERN Indico
search_category_events(category_id=72, instance="cern")

# First page of contributions for a meeting
get_event_contributions(event_id=1234567, instance="cern")

# Built-in event minutes appear in the note field (note.html contains HTML)
get_event_details(event_id=1574842, instance="cern")

# Omit minutes from the event and all nested contributions
get_event_details(event_id=1574842, include_notes=False, instance="cern")

# Category-wide contribution listings omit minutes unless explicitly requested
get_category_contributions(category_id=72, include_notes=True, instance="cern")

# Continue with paging using `next_offset`
get_event_contributions(event_id=1234567, limit=100, offset=0, instance="cern")

# Full session/agenda structure of a conference
get_event_sessions(event_id=9876543, instance="su")

# Full-text search
search_events_by_keyword("dark matter", instance="cern")

# Navigate the category hierarchy
list_category_info(category_id=0, instance="su")

# First page of attachments for an event
list_event_attachments(event_id=1234567, instance="cern")

# Continue with paging using `next_offset`
list_event_attachments(event_id=1234567, limit=100, offset=0, instance="cern")

# List attachments for a specific contribution
list_event_attachments(event_id=1234567, contribution_id=42, instance="cern")

# Download a file (URL from list_event_attachments output)
download_attachment(download_url="https://indico.cern.ch/event/.../file.pdf")
```

When something fails, the error text starts with a category such as
`[insufficient_scope]` and says what to do;
[Troubleshooting](troubleshooting.md) has the full list. Next, see
[Configuration](configuration.md) for several instances, token scopes and room
booking.
