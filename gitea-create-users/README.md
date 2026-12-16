# gitea-create-users

Go through the list of e-mails, create a Gitea account for each (*if it does not have one yet*) and add the users (*both the new and the already existing ones, except the ones that are not activated or have sign-in disabled*) to a specified team:

``` sh
$ set -a; . ./gitea-access-token.env; set +a
$ python ./gitea-create-users.py ../_common/emails.txt \
    --url https://YOUR.GITEA.HOST \
    --organization SOME-ORGANIZATION \
    --team SOME-TEAM \
    --output-format ./template.txt \
    --dry-run
```

The username for every new account is the (*normalized*) part of the e-mail before `@`. Every account gets a random temporary password that the user has to change on first login. The passwords are saved to `created-users.txt` in the current directory in the format of a template given with `--output-format` or as a plain list if no `--output-format` was provided.

The API token in `GITEA_TOKEN` has to belong to a site administrator and needs these scopes:

- `write:admin`: searching for existing e-mails and creating accounts;
- `read:user`: checking the token's user, existing usernames and whether an existing account is active;
- `write:organization`: finding the team and adding users to it (*only needed with `--organization` and `--team`*).

The script has been tested with Gitea API 28.3.0.
