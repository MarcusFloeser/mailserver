# Mail wurde in den Ordner Junk verschoben -> rspamd lernt "Spam"
require ["vnd.dovecot.pipe", "copy", "imapsieve", "environment", "variables"];

if environment :matches "imap.user" "*" {
    set "username" "${1}";
}
pipe :copy "rspamd-learn.sh" ["spam", "${username}"];
