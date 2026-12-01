EXCLUDE := .* _* venv/ *.service Makefile voice-history debug.py claude ./
EXCLUDE_FLAGS := $(foreach pattern,$(EXCLUDE),--exclude='$(pattern)')
SERVICES := monika monika-https
HTTPS_PORT := 3334
DEBUG_PORT := 3337

# Shared venv on fs1 (NFS), reused by every machine instead of a per-host install.
VENV := /mnt/fs1/shared/venvs/monika

# The account the services run as, which owns the deployed files.
SERVICE_USER := svc-monika
DEPLOY := /usr/local/sbin/monika-deploy
SUDOERS := /etc/sudoers.d/50-monika

# monika-deploy carries the same exclude list.
dryrun:
	rsync -avn ${EXCLUDE_FLAGS} --exclude=monika-deploy --exclude='*.sudoers' ./ \ /usr/local/bin/monika/

# Deploy the code on deploy1. Runs as tjohannessen or svc-monika: both may run
# the installer through sudo without a password (see 50-monika.sudoers).
install:
	@test -x $(DEPLOY) || { echo "No $(DEPLOY) yet: run 'make installer' as root first." >&2; exit 1; }
	sudo -n $(DEPLOY)

# Install or update the installer itself and everything root-level: the deploy
# script, its sudoers rule, the unit files, the firewall ports and the state
# directories. Run as root on deploy1 (through the approval flow). Then deploys
# the code once.
installer:
	@test "$$(id -u)" -eq 0 || { echo "make installer must run as root." >&2; exit 1; }
	visudo -cf 50-monika.sudoers
	install -o root -g root -m 0755 monika-deploy $(DEPLOY)
	install -o root -g root -m 0440 50-monika.sudoers $(SUDOERS)
	# install -m, not cp: the NFS home forces 0711, and systemd grumbles about
	# executable unit files.
	install -o root -g root -m 0644 $(SERVICES:%=%.service) /etc/systemd/system/
	firewall-cmd --permanent --add-port=3333/tcp
	firewall-cmd --permanent --add-port=$(HTTPS_PORT)/tcp
	firewall-cmd --reload
	mkdir -p /var/lib/monika/memory.d
	chown $(SERVICE_USER) -R /var/lib/monika/memory.d
	mkdir -p /etc/monika
	#mkdir -p /etc/monika/files/html
	#mkdir -p /etc/monika/files/notes
	chmod -R o+rw /etc/monika
	if [ ! -e /etc/monika/tags.json ]; then echo "[]" > /etc/monika/tags.json; fi
	# monika-deploy writes here as the service user, so it must own all of it.
	mkdir -p /usr/local/bin/monika
	chown $(SERVICE_USER) -R /usr/local/bin/monika
	systemctl daemon-reload
	systemctl enable $(SERVICES)
	$(DEPLOY)
	systemctl status --no-pager $(SERVICES)

uninstall:
	@test "$$(id -u)" -eq 0 || { echo "make uninstall must run as root." >&2; exit 1; }
	-systemctl disable --now $(SERVICES)
	rm -f $(SERVICES:%=/etc/systemd/system/%.service) $(DEPLOY) $(SUDOERS)
	systemctl daemon-reload
	rm -rf /usr/local/bin/monika
	rm -rf /etc/monika
	rm -rf /var/lib/monika/memory.d
	firewall-cmd --permanent --remove-port=3333/tcp
	firewall-cmd --permanent --remove-port=$(HTTPS_PORT)/tcp
	firewall-cmd --reload

debug:
	$(VENV)/bin/python3 -m uvicorn server:app --port $(DEBUG_PORT) --host 0.0.0.0

cli:
	mkdir -p /usr/local/bin/monika
	cp monika /usr/local/bin/monika/monika
	cp settings.json /usr/local/bin/monika/settings.json
	chmod +x /usr/local/bin/monika/monika

commit:
	cp settings.json settings.json.tmp
	jq 'walk(if type != "object" then null else . end)' settings.json > tmp.json && mv tmp.json settings.json
	git add settings.json
	git commit
	mv settings.json.tmp settings.json
