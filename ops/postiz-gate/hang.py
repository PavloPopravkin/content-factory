"""A factory that takes the question and never answers it; stand.py runs this check against a real Caddy."""
import socket, threading, time
QUESTION=b"GET /policy/gate "
def hanging_factory(port,request,reached,timeout=3.0):
    """Listen on `port`, call `request()` and return (its answer, seconds from the question to the answer, problems).

    `timeout` is response_header_timeout of the Caddy block; `reached` lists the requests that got through to Postiz.
    An answer that came before the timeout, or without a question to the factory, proves nothing about a hang.
    """
    asked=[]  # (moment, first bytes, connection): the connection stays open, a closed one is another failure
    server=socket.create_server(("127.0.0.1",port))
    def serve():
        while True:
            try: connection,_=server.accept()
            except OSError: return
            start,limit=b"",time.monotonic()+timeout
            try:
                while len(start)<len(QUESTION):  # the question may come in pieces
                    connection.settimeout(max(limit-time.monotonic(),.001))
                    piece=connection.recv(len(QUESTION)-len(start))
                    if not piece: break
                    start+=piece
            except OSError: pass
            asked.append((time.monotonic(),start,connection))
    thread=threading.Thread(target=serve,daemon=True); thread.start()
    try: answer=request(); end=time.monotonic()
    finally: server.shutdown(socket.SHUT_RDWR); thread.join(timeout+1); server.close()
    questions=[moment for moment,start,_ in asked if start==QUESTION]
    for _,_,connection in asked: connection.close()
    waited=end-questions[0] if questions else 0.0
    problems=[]
    if answer[0] not in (502,504): problems.append(f"status {answer[0]}")
    if not questions: problems.append("the factory got no question")
    elif not timeout*.9<=waited<=timeout+2: problems.append(f"answered after {waited:.1f} s, the timeout is {timeout} s")
    if reached: problems.append(f"reached Postiz: {reached}")
    return answer,waited,problems
