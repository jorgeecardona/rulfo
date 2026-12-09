# Use cases

Find your case to see what rulfo does for it today and what it does not do yet.

| Word | Meaning |
|---|---|
| Today | You can call it from Python. |
| Designed | A [model with rules](designs.md) exists. There is nothing for you to call. |
| Idea | Nothing is designed. |

## Calls between services

Today:

- One side asks, the other answers once or many times: [`request` and `stream`](python.md).
- Each call has a deadline and ends `completed`, `busy`, `expired` or `unroutable`.
- A caller that stops waiting cancels the handler, when the STOP arrives.
- A server with many named clients: [`Server`](server.md).

## Settings and state

Today: one side keeps the newest value of a key, and the other side gets it now, after each change
and after a reconnect ([`latest`](latest.md)). A slow reader skips old values.

## Tasks for workers

Today: one task goes to one of several workers and never runs on two of them
([`request_one`](server.md#one-task-for-one-of-several-workers)). No task is kept after its
deadline.

Designed: a [queue that stores tasks](designs.md#stored-queue) and retries them.

## Events for many programs

Today: no. Each value of `latest` replaces the one before it, so events can be skipped without a
count.

Designed: [publish an event once](designs.md#publish), with a bounded queue for each subscriber
that drops the oldest and tells how many were missed.

## Agents on remote machines

Today:

- The agent connects out, over TCP with TLS, or over a WebSocket with a
  [class that you copy](transports.md).
- The server asks the agent, and knows [who is connected](server.md#who-is-connected).
- Your program checks who is calling before it hands the connection to rulfo.
- A [`Body`](large-bodies.md) goes in chunks that let other messages through.

## Training on many machines

Training rounds with clients that come and go, such as federated learning.

Today:

- Send each client a request with a deadline.
- A body above 16 MiB (`Config.max_length`) goes as a [`Body`](large-bodies.md): in chunks that
  go on after a reconnect, in either direction, as a request.

Designed: [one task to several clients](designs.md#quorum), done when enough completed it.

Idea:

- Calls that block, for training loops without asyncio.
- Shared memory between processes of one machine.

Not planned: moving data between GPUs. NCCL and similar libraries do that.

## Model serving on several machines

Today: send a prompt with `stream` and read tokens as replies. Load can be a `latest` value that
your router watches. Cancel stops the handler.

Not planned: moving caches between GPUs.

## Live audio, such as dictation

Today:

- Send recorded audio in one request, as bytes or as a [`Body`](large-bodies.md).
- Send audio while it is recorded, as a
  [body of unknown length](large-bodies.md#a-body-of-unknown-length). The handler reads each piece
  as it arrives, and text goes back while you write. A cut fails the body: it is not sent again.
- A C program does the same with [`poll()`](large-bodies.md#from-c), without Python.

Idea: a C and C++ library that you install. The C core and its header `core/include/rulfo.h`
exist, but they are not packaged or supported on their own.

## Live calls, video and music

Today: no. rulfo delivers every byte in order, so one lost packet delays everything behind it.
WebRTC is built for live media, and rulfo can carry the messages that set a call up.

Designed:

- [Several ordered streams in one connection](designs.md#streams) (QUIC).
- [The newest value over a network that loses messages](designs.md#network).

Idea: data that is sent once, and is dropped when it is lost.

Not planned: audio and video compression, and smoothing of uneven arrival times.

## Groups of peers

Today: one server and its named clients, or two peers.

Idea: learn which peers are alive without one server.
