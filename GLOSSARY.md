# Refunds

The words this project uses for getting a customer's money back safely. Code, tests and docs use these names.

## Language

**Payment**:
Money captured from a customer. It decides how much can be refunded in total.
_Avoid_: Transaction

**Refund**:
One request to send part or all of a payment back. Its amount never changes.
_Avoid_: Reversal, credit

**Retry**:
A new refund that replaces one that failed. It has its own refund ID and names the refund it replaces.
_Avoid_: Attempt, resend

**Original**:
The refund that a retry replaces.
_Avoid_: Parent, first try

**Event**:
One claim a provider makes about a refund. Sending the same event again adds nothing new.
_Avoid_: Message, update

**Delivery**:
One arrival of an event. The same event can be delivered many times. The delivery ID is called `attempt_id` in the API.
_Avoid_: Webhook

**Evidence**:
The different things said about a refund, each kept once. The rules decide from this, so repeats and arrival order never matter.
_Avoid_: History, log

**Lookup**:
An answer we got by asking the provider about a refund, instead of waiting to be told.
_Avoid_: Poll, sync

**Confirmed failure**:
A refund that reads as failed, and either its latest lookup also says failed or a person decided it was not paid. Only this can be retried.

**Sender**:
The part of the app that asks the provider to pay a refund. It saves a note before it asks, so a crash can be noticed.
_Avoid_: Worker, job runner

**Reference**:
Our name for a refund at the provider: the workspace ID and the refund ID together. Using it again means "the same refund", never "another one".
_Avoid_: Idempotency key

**Stuck**:
The provider gave no usable answer after eight tries. The money may or may not have moved, so a person needs to look.

**Review**:
The evidence for a refund disagrees, so its money is not counted as refunded and a person needs to look.
_Avoid_: Error

**Decision**:
A named person's answer to "did the customer get this money?", with a reason. It covers the evidence they saw. New evidence that disagrees sends the refund back to review.
_Avoid_: Override, approval

**Reviewer**:
A person allowed to make decisions. Each one signs in under their own name.

**Store**:
A shop that uses the desk. A demo store belongs to one visitor and never touches real money.
_Avoid_: Account, tenant

**Order**:
What the customer bought, with one payment behind it. It is kept in its own workspace.

**Desk**:
The pages where a store's people send refunds and answer questions about them.
_Avoid_: Dashboard, console

**Ticket**:
The random ID made when the send form opens. It becomes the refund's ID, so two clicks are one refund.

**Customer link**:
The address of the page where a customer follows their refund. If the refund was sent again, the link shows the newest one.
_Avoid_: Tracking URL
