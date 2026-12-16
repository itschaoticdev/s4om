"""Ticket #4 freeze: the game's main thread must never block on a send.

A peer that stops reading used to fill the TCP buffer; _send_json's sendall then blocked the
caller - usually the game's main thread - and the whole game froze. Real sockets here:
  1. a peer that never reads: thousands of sends return at once, then the backlog cap cuts it off
  2. a peer that's stuck mid-frame: the stall check cuts it off (and unblocks the writer)
  3. a normal peer: every frame arrives, whole and in order
Run:  python tools/send_queue_test.py
"""
import os
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import two_process_test as t  # noqa: E402

res = []


def check(name, ok):
    res.append(bool(ok))
    print("PASS" if ok else "FAIL", name)


def pair():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    a = socket.create_connection(srv.getsockname())
    b, _ = srv.accept()
    srv.close()
    return a, b


def main():
    t._install_game_stubs()
    sys.path.insert(0, t.SRC)
    from multimod import network
    logs = []
    network._log = logs.append
    network._is_host = False
    network._my_player_id = 1
    blob = "x" * 64 * 1024                     # 64 KB per message

    # 1. peer never reads
    a, b = pair()
    network.OUTBOX_MAX_BYTES = 4 * 1024 * 1024
    t0 = time.time()
    oks = [network._send_json(a, {"type": "big", "data": blob}) for _ in range(200)]   # ~13 MB
    took = time.time() - t0
    check("send: 200 x 64 KB to a peer that never reads returns at once ({:.2f}s)".format(took), took < 2.0)
    check("send: backlog cap reached -> later sends refused", oks[0] and not oks[-1])
    check("send: connection cut off with a reason in the log",
          any("isn't keeping up" in str(m) for m in logs))
    a.close()
    b.close()

    # 2. peer stuck mid-frame: the stall check cuts it off
    network.OUTBOX_MAX_BYTES = 64 * 1024 * 1024
    network.OUTBOX_STALL = 0.3          # loopback trickles ~1 frame/s - a 0.3s frame counts as stuck
    a, b = pair()
    a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)     # small buffers: really gets stuck
    b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    reader_done = []                  # stands in for _recv_loop: blocked in recv on the same socket

    def reader():
        try:
            a.recv(10)
        except OSError:
            pass
        reader_done.append(1)
    threading.Thread(target=reader, daemon=True).start()
    for _ in range(400):
        network._send_json(a, {"type": "big", "data": blob})
    box = None
    end = time.time() + 10.0          # 12-15: was a fixed 1.6 s - a loaded box got there later (flaky)
    while time.time() < end:
        time.sleep(0.1)
        box = network._outboxes.get(id(a))
        if box is not None and box.stalled():
            break
    check("send: writer is stuck on the full socket", box is not None and box.stalled())
    network._check_outboxes()
    box.thread.join(5.0)
    end = time.time() + 5.0
    while not reader_done and time.time() < end:
        time.sleep(0.05)
    check("send: stall check cut the peer off", box.dead and not box.thread.is_alive())
    check("send: stall reason logged", any("stopped receiving" in str(m) for m in logs))
    # 12-15: Windows shutdown() alone left the recv loop blocked - the peer was only cut off on paper
    check("send: cut-off also ends the recv side", bool(reader_done))
    a.close()
    b.close()

    # 3. normal peer: all frames, in order, from several threads at once
    network.OUTBOX_STALL = 30.0
    a, b = pair()
    got = []
    done = threading.Event()

    def reader():
        import pickle
        from struct import unpack
        buf = b""
        while len(got) < 300:
            chunk = b.recv(65536)
            if not chunk:
                break
            buf += chunk
            while len(buf) >= 44:
                n = unpack(">QI", buf[:12])[0]
                if len(buf) < 44 + n:
                    break
                got.append(pickle.loads(buf[44:44 + n]))
                buf = buf[44 + n:]
        done.set()
    threading.Thread(target=reader, daemon=True).start()

    def sender(k):
        for i in range(100):
            network._send_json(a, {"type": "seq", "k": k, "i": i, "pad": "y" * (i * 37 % 5000)})
    ths = [threading.Thread(target=sender, args=(k,)) for k in range(3)]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    done.wait(10)
    check("send: all 300 frames arrived whole", len(got) == 300)
    check("send: each thread's frames stay in order",
          all([m["i"] for m in got if m["k"] == k] == list(range(100)) for k in range(3)))
    network._drop_send_lock(a)
    time.sleep(0.2)
    check("send: closing the connection stops its writer thread",
          id(a) not in network._outboxes)
    a.close()
    b.close()

    # 4. 12-11: a save bigger than the cap (here 30 MB vs an 8 MB cap) sent paced to a slow reader:
    # nobody is cut off and every byte arrives (before: whole save queued at once -> "isn't keeping up")
    network.OUTBOX_MAX_BYTES = 8 * 1024 * 1024
    logs[:] = []
    a, b = pair()
    total = [0]
    finished = threading.Event()

    def slow_reader():
        while total[0] < 470 * 65536:
            chunk = b.recv(262144)
            if not chunk:
                break
            total[0] += len(chunk)
            time.sleep(0.002)
        finished.set()
    threading.Thread(target=slow_reader, daemon=True).start()
    sent_ok = [True]

    def paced():
        big = "z" * (64 * 1024)
        for _ in range(470):                     # ~30 MB of 64 KB chunks
            if not network.wait_send_room(timeout=20.0):
                sent_ok[0] = False
                return
            network._send_json(a, {"type": "save_chunk", "data": big})
    th = threading.Thread(target=paced)
    t0 = time.time()
    th.start()
    th.join(60)
    finished.wait(30)
    check("save pacing: 30 MB through an 8 MB cap, nobody cut off ({:.1f}s)".format(time.time() - t0),
          sent_ok[0] and not any("isn't keeping up" in str(m) for m in logs))
    check("save pacing: every byte arrived", total[0] >= 470 * 65536)
    check("save pacing: never waits on the main thread", network.wait_send_room(limit=-1, timeout=0.01) is True)
    check("save pacing: room rule", network.send_room_ok([0, 1024]) and not network.send_room_ok([0, 2 * 1024 * 1024]))
    network._drop_send_lock(a)
    a.close()
    b.close()

    # 5. 12-12: the joiner drops mid-save -> the host stops and says so (was "Save sent!" to nobody);
    # a joiner reconnecting mid-way (new socket, same id) doesn't count as still receiving
    from multimod import lobby
    import tempfile
    L = lobby.receivers_left
    check("save receivers: rule", L({1}, {1, 2}) and not L({1}, {2}) and not L({1}, set()) and L(set(), set()))
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "Slot_00000001.save"), "wb") as f:
        f.write(os.urandom(600 * 1024))
    old_dir, old_room, old_bc, old_notify = lobby.SAVES_DIR, network.wait_send_room, network._broadcast, lobby._notify
    sock1, sock2 = object(), object()
    sent = []
    try:
        lobby.SAVES_DIR = d
        lobby._notify = lambda m: sent.append(("NOTIFY", m))
        network.wait_send_room = lambda *a, **k: True

        def bc(msg):
            sent.append(msg.get("type"))
            if sum(1 for s in sent if s == "save_chunk") == 3:      # joiner drops, reconnects on a new socket
                network._clients[1] = (sock2, ("x", 2))
        network._broadcast = bc
        network._clients.clear()
        network._clients[1] = (sock1, ("x", 1))
        ok, desc = lobby.host_send_save_file("Slot_00000001.save")
        chunks = sum(1 for s in sent if s == "save_chunk")
        check("save receivers: joiner gone mid-save -> stopped, not 'Save sent!' ({} chunks, {})".format(chunks, desc),
              ok is False and chunks == 3 and "save_chunk_done" not in sent
              and not any(isinstance(s, tuple) and "Save sent" in s[1] for s in sent))
        sent[:] = []
        network._clients[1] = (sock1, ("x", 1))
        network._broadcast = lambda msg: sent.append(msg.get("type"))
        ok, desc = lobby.host_send_save_file("Slot_00000001.save")
        check("save receivers: joiner stays -> whole save + done", ok is True and "save_chunk_done" in sent)
    finally:
        lobby.SAVES_DIR, network.wait_send_room, network._broadcast, lobby._notify = old_dir, old_room, old_bc, old_notify
        network._clients.clear()

    print("SEND QUEUE {} ({}/{})".format("PASS" if all(res) else "FAIL", sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    sys.exit(main())
