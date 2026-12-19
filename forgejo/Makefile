FORGEJO_USER ?= wpowiertowski
TOKEN_DIR := $(HOME)/.config/forgejo-mirror

down:
	docker compose -f compose.yml down

pull:
	docker compose -f compose.yml pull

up:
	docker compose -f compose.yml up -d

logs:
	docker compose -f compose.yml logs --tail 100 -f

# Create the admin account that owns the mirrors. Prints a one-time password to change at first login.
admin:
	docker compose -f compose.yml exec forgejo forgejo admin user create --admin \
		--username $(FORGEJO_USER) --email $(EMAIL) --random-password --must-change-password

# Create the API token mirror-sync.py uses and store it without printing it. Run it after the
# admin's first login: Forgejo refuses tokens while a password change is pending. Deleting a
# user's repo (to re-create a mirror with a new GitHub token) needs write:user. Each run makes
# a new token (names must be unique) and replaces the stored one only if that succeeded;
# revoke old ones under Settings > Applications.
mirror-token:
	install -d -m 700 $(TOKEN_DIR)
	umask 077 && docker compose -f compose.yml exec -T forgejo forgejo admin user generate-access-token \
		--username $(FORGEJO_USER) --token-name mirror-sync-$$(date +%Y%m%d-%H%M%S) \
		--scopes write:repository,write:user --raw > $(TOKEN_DIR)/forgejo.token.new \
		&& mv $(TOKEN_DIR)/forgejo.token.new $(TOKEN_DIR)/forgejo.token

# Run one mirror pass now instead of waiting for cron.
mirror-sync:
	python3 mirror-sync.py

.PHONY: down pull up logs admin mirror-token mirror-sync
