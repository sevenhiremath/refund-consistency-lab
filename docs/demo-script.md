# Demo script

About two minutes. Open the live site once before you start, because the free server sleeps.

| On screen | Say |
|---|---|
| **Front page** | "HISAAB sends refunds for small online stores, and never pays one twice." |
| **Open the demo store** | "Nine refunds. Seven need nothing from me. Two do." |
| **Send a refund**, double click the button | "I clicked twice. It sent one. The refund's ID is made when the form opens, so the second click finds the first refund." |
| Wait for it to turn to **Paid** | "A background sender paid it. It saves a note before it pays, so after a crash it asks what happened before it sends anything." |
| **Check it** on Meera's refund | "The provider said this failed, then said it worked. The app will not guess, so it asks me." |
| Answer **No**, then **Send it again** | "My answer is saved with how I checked. Now it is safe to send again." |
| **See it** | "This is what the customer sees. Their old link follows the new refund." |

If someone asks how you know it works, run `python tools/crash_drill.py`. It kills real
processes at every step and counts the payments.

Do not say it prevents every double payment. If the provider wrongly says "failed" and the
refund is sent again, both can be paid. Then the app notices and says how much to ask back.

Say plainly that the demo's payment provider is pretend.
