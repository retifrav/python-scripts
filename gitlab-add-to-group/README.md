# gitlab-add-to-group

Go through the list of e-mails, check for existing users in GitLab and add them to a specified group:

``` sh
$ set -a; . ./gitlab-access-token.env; set +a
$ python ./gitlab-add-to-group.py ../_common/emails.txt \
    --url https://YOUR.GITLAB.HOST \
    --group SOME-GROUP \
    --dry-run
```
