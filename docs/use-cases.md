# Use cases

Find your case to see what rulfo does for it today and what it does not do yet. "Planned" means
that there is no code for you to call. Some designs have a [model](model.md).

## Calls between services

Today:

- One side asks, the other answers once or many times: [`request` and `stream`](python.md).
- Each call has a deadline and ends `completed`, `busy`, `expired` or `unroutable`.
- A caller that stops waiting cancels the handler, when the STOP arrives.
- A server with many named clients: [`Server`](server.md).

Planned: nothing.

## Settings and state

Today: one side keeps the newest value of a key, and the other side gets it now, after each change
and after a reconnect ([`latest`](latest.md)). A slow reader skips old values.

Planned: nothing.

## Tasks for workers

Today: one task goes to one of several workers and never runs on two of them
([`request_one`](server.md#one-task-for-one-of-several-workers)).

Planned: a queue that stores tasks and retries them ([model](model.md#stored-queue)). Today no
task is kept after its deadline.

## Events for many programs

Today: no. Each value of `latest` replaces the one before it, so events can be skipped without a
count.

Planned: publish an event once, with a bounded queue for each subscriber that drops the oldest and
tells how many were missed ([model](model.md#publish)).

## Agents on remote machines

Today:

- The agent connects out, over TCP with TLS or a WebSocket ([Transports](transports.md)).
- The server asks the agent, and knows [who is connected](server.md#who-is-connected).
- Your program checks who is calling before it hands the connection to rulfo.

Planned: large transfers that let other messages through while they are on the way.

## Training on many machines

Training rounds with clients that come and go, such as federated learning.

Today: send each client a request with a deadline. A body and its key fit in 16 MiB by default
(`Config.max_length`).

Planned:

- Large bodies in chunks, which go on after a reconnect ([model](model.md#chunks)).
- One task to several clients, done when enough completed it ([model](model.md#quorum)).
- Calls that block, for training loops without asyncio.
- Shared memory between processes of one machine.

Not planned: moving data between GPUs. NCCL and similar libraries do that.

## Model serving on several machines

Today: send a prompt with `stream` and read tokens as replies. Load can be a `latest` value that
the router watches. Cancel stops the handler.

Planned: large bodies in chunks.

Not planned: moving caches between GPUs.

## Live audio, such as dictation

Today: send recorded audio in one request, and read the text as replies.

Planned:

- A body that is still being produced, sent piece by piece ([model](model.md#stream-body)), with
  replies while it is sent.
- A way to use the C core from C and C++ programs without Python.

## Live calls, video and music

Today: no. rulfo delivers every byte in order, so one lost packet delays everything behind it.
WebRTC is built for live media, and rulfo can carry the messages that set a call up.

Planned:

- Several ordered streams in one connection (QUIC, [model](model.md#streams)).
- Data that can be lost and is never sent again ([model](model.md#network)).

Not planned: audio and video compression, and smoothing of uneven arrival times.

## Groups of peers

Today: one server and its named clients, or two peers.

Planned: learning which peers are alive without one server. Not designed yet.
