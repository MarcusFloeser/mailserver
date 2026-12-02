# Läuft vor den Filtern des Benutzers: von rspamd als Spam markierte Mails
# landen im Ordner Junk (Filter und Abwesenheitsnotiz greifen dann nicht).
require ["fileinto", "mailbox"];

if anyof (header :is "X-Spam" "Yes",
          header :matches "X-Spam-Status" "Yes*") {
    fileinto :create "Junk";
    stop;
}
