IMAGE   ?= factory-worker
TAG     ?= 0.3.2
PROFILE ?= standard

# Root only long enough to install the firewall; entrypoint then drops to
# 'worker' with no capabilities.
SECURITY = --cap-drop=ALL --cap-add=NET_ADMIN --cap-add=NET_RAW \
           --cap-add=SETUID --cap-add=SETGID --cap-add=SETPCAP \
           --security-opt=no-new-privileges

PROFILE_standard = --cpus=2 --memory=2560m --memory-swap=2560m --pids-limit=512
PROFILE_heavy    = --cpus=2 --memory=4g    --memory-swap=4g    --pids-limit=1024

RUN = docker run --rm $(SECURITY) $(PROFILE_$(PROFILE))

.PHONY: build selftest shell size

build:
	docker build -t $(IMAGE):$(TAG) docker/worker

selftest:
	$(RUN) $(IMAGE):$(TAG) selftest

shell:
	$(RUN) -it $(IMAGE):$(TAG) shell

size:
	docker image ls $(IMAGE):$(TAG) --format '{{.Repository}}:{{.Tag}}  {{.Size}}'
