# API reference

Every public name of `rulfo`, from the docstrings. Start with `Peer` for one remote party and
`Server` for many. The guide pages explain how to use them: [Peer](python.md),
[Latest value](latest.md), [Server](server.md), [Transports](transports.md),
[Errors](errors.md), [Testing](testing.md).

## Peer and Server

::: rulfo.Peer

::: rulfo.Server

::: rulfo.Request

::: rulfo.Result

::: rulfo.Stream

::: rulfo.Reply

::: rulfo.Watch

::: rulfo.Store

::: rulfo.NameStores

::: rulfo.Value

::: rulfo.udp_hold

::: rulfo.udp_watch

::: rulfo.UdpHolder

::: rulfo.UdpWatch

::: rulfo.Outcome

::: rulfo.Config

::: rulfo.Call

::: rulfo.Body

::: rulfo.request_quorum

::: rulfo.Quorum

::: rulfo.QuorumOutcome

::: rulfo.Known

## Transports

::: rulfo.Transport

::: rulfo.StreamTransport

::: rulfo.testing

## Exceptions

::: rulfo.RulfoError

::: rulfo.PeerClosed

::: rulfo.ProtocolError

::: rulfo.Silent

::: rulfo.Overloaded

::: rulfo.StreamStalled

::: rulfo.NotCompleted

::: rulfo.RemoteError

::: rulfo.CallError

::: rulfo.BodyChanged

::: rulfo.BodyFailed

::: rulfo.BodyCut

::: rulfo.BodyEnded

::: rulfo.BodyOverflow

::: rulfo.Busy

## Without asyncio

`PeerState` is the logic of `Peer` without I/O and without a clock. `receive` and `poll`
return the events below.

For [`latest`](latest.md), a watcher calls `watch`, and a holder passes a `Store` and calls
`send_due` while `due` is not 0 and its transport has room.

::: rulfo.PeerState

::: rulfo.WatchState

::: rulfo.LatestState

::: rulfo.Ready

::: rulfo.Closed

::: rulfo.ReplyReceived

::: rulfo.Ended

::: rulfo.Failed

::: rulfo.PieceReceived

::: rulfo.BodyAcked

::: rulfo.RequestReceived

::: rulfo.StopReceived

::: rulfo.ValueReceived

::: rulfo.WatchEnded

::: rulfo.WatchReceived

::: rulfo.WatchClosed
