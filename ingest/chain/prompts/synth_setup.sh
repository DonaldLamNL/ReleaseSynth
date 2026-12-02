#!/bin/bash
# setup.sh runs first, inside every fresh container of the B image (working directory /testbed), and again when the task
# image is built, with the network. Put here what the environment lacks for this task: a package, a toolchain, a test
# dependency, the reporter test.sh uses, python3 when the image has none (the verifier needs it). It only adds: what
# must go (copies of the change's code) goes in clean.txt. It must exit 0 and must not modify the project's tracked
# files. Leave it as it is when nothing is needed.
set -e
