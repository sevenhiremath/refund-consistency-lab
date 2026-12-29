# Demo script

About two minutes. Open the live site once before you start, because the free server sleeps.

| On screen | Say |
|---|---|
| **Overview** | "This service pays a refund once, even when things break. The provider is pretend, but the code is real." |
| **Story**, scene 1 | "Both apps ask the provider to pay. The money goes out, then both apps die before they save that." |
| Scene 2 | "Mine wrote a note before it paid, so it asks what happened. The simple one pays again. That is two thousand rupees for a one thousand rupee refund." |
| Scene 3 and 4 | "This refund failed. Support clicks retry twice. Mine allows one." |
| Scene 5 | "Now the provider says the failed one had worked. No app can prevent that. Mine notices, stops counting the money and asks a person." |
| Scene 6 | "A named person closes it, and the app says how much to get back." |
| **Demo**, first scenario, **Run to end** | "Here one notice arrives three times. It counts three hundred, not nine hundred." |

If someone asks how you know it works, run `python tools/crash_drill.py`. It kills real
processes at every step and counts the payments.

Do not say it prevents every double payment. Scene 5 shows the one it can only detect.
