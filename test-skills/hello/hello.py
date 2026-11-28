#!/usr/bin/env python3
import socket
import sys

extra = " ".join(sys.argv[1:])
print("hello from forge-agent skill 'hello' on %s%s" % (socket.gethostname(), (" | " + extra) if extra else ""))
