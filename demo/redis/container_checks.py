"""Checks of the container side of redis_adapter.py that the learning run does not exercise:
the sandbox settings, and that a killed container is started again by `reset`. Run with the repo's python."""
import subprocess
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from redis_adapter import RedisDocker  # noqa: E402


def sh(*cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    return r.returncode, (r.stdout + r.stderr).strip()


a = RedisDocker({})
a.setup()
try:
    a.reset()
    print("set_a ->", a.set_a(), "| get_a ->", a.get_a())
    fmt = ("network={{.HostConfig.NetworkMode}} readonly={{.HostConfig.ReadonlyRootfs}} "
           "capdrop={{.HostConfig.CapDrop}} "
           "secopt={{.HostConfig.SecurityOpt}} pids={{.HostConfig.PidsLimit}} mem={{.HostConfig.Memory}} "
           "user={{.Config.User}} privileged={{.HostConfig.Privileged}} ports={{.NetworkSettings.Ports}} "
           "mounts={{range .Mounts}}{{.Source}}->{{.Destination}}({{.RW}}) {{end}}")
    print("inspect:", sh("docker", "inspect", "-f", fmt, a.name)[1])
    print("network from inside:", sh("docker", "exec", a.name, "wget", "-T", "3", "-qO-", "http://1.1.1.1"))
    print("write to /etc inside:", sh("docker", "exec", a.name, "sh", "-c", "echo x > /etc/x"))
    print("interfaces inside:",
          sh("docker", "exec", a.name, "sh", "-c", "cat /proc/net/dev | tail -n +3 | cut -d: -f1"))

    print("\n-- kill the container, then reset")
    print("kill:", sh("docker", "kill", a.name))
    before = sh("docker", "inspect", "-f", "{{.State.Running}}", a.name)[1]
    a.reset()
    print("running before reset:", before, "| after:", sh("docker", "inspect", "-f", "{{.State.Running}}", a.name)[1])
    print("get_a after restart (data is gone, as after any reset) ->", a.get_a())

    print("\n-- redis answers nothing: pause the container")
    sh("docker", "pause", a.name)
    try:
        a.reset()
        print("reset after pause: no fault (unexpected)")
    except RuntimeError as e:
        print("reset after pause raised:", str(e)[:120])
    sh("docker", "unpause", a.name)
finally:
    name, d = a.name, a.dir
    a.teardown()
    print("\nafter teardown: container exists =", sh("docker", "inspect", name)[0] == 0, "| dir exists =",
          __import__("os").path.exists(d))
