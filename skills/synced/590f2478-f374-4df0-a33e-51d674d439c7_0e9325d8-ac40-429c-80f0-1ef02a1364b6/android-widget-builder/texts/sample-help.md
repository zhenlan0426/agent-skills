With no curl, the phone makes the first real request, and it installs no widget if 1 request gets a 4xx, a reply over 512 KB or a redirect to a host outside "hosts", also if the code catches it. So before the sample, mend the code:
- Take a documented API or a feed that needs no key, not a web page or a site's private API. A page such as a YouTube channel is too large, and stooq.com wants a key.
- Ask for the smallest reply: 1 team, 1 day, few rows. A season's schedule or a league's list can be too large.
- Make only the requests that the core needs: no spare source, no next season, no id that you are not sure of.
- Throw only if the main value is missing. Leave out any other part that is missing or null.
- Say in your reply that you could not try the source, and that Fix with Claude mends it if the phone refuses it.
How to write a reply that you cannot get with curl. The pictures, and your own look at them, are only as true as this sample:
- It is what the API would send for the sample place and the clock of this check (both are in a note below), in the zone and the units that the request asks for. Its times cover today and the days that the widget shows.
- Its values agree with each other: the current value is the value of the current hour, the low and the high of a day are those of its hours, a total is the sum of its parts, a change fits the series.
- It looks real: uneven steps (no sine, no straight ramp), real names and titles, each item different, words as long as real ones.
- Code that asks 1 address several times for different items (a random article) gets the same reply each time. Give each call a mark of its own in the query ("?n=2"), and a reply for each.
