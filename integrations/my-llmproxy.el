;;; my-llmproxy.el --- Opt-in llmproxy backend for gptel -*- lexical-binding: t; -*-

;; Self-contained gptel integration for an llmproxy gateway.
;; The companion `emacs-curl' wrapper supplies the client token from a secret
;; manager, so gptel itself never holds the credential.
;;
;; Customize `my/llm-curl' to point at your installed `emacs-curl' copy.

(require 'cl-lib)
(require 'json)
(require 'subr-x)

(defvar gptel-model)
(defvar gptel-backend)
(defvar gptel-use-curl)
(defvar gptel--known-backends)
(defvar gptel-curl-extra-args)
(defvar gptel-proxy)

(defgroup my-llmproxy nil
  "gptel backend for a local or remote llmproxy gateway."
  :group 'applications)

(defcustom my/llm-curl
  (or (getenv "LLMPROXY_CURL_WRAPPER")
      (expand-file-name ".local/bin/llmproxy-emacs-curl" (or (getenv "HOME") "~")))
  "Path to the secret-free llmproxy curl wrapper."
  :type 'file)

(defcustom my/llm-host "127.0.0.1:9071"
  "Gateway host and port, matching the wrapper's LLMPROXY_BASE_URL."
  :type 'string)

(defcustom my/llm-protocol "http"
  "Gateway protocol (\"http\" for loopback, \"https\" for TLS)."
  :type '(choice (const "http") (const "https")))

(defcustom my/llm-default-model "qwen3.6-flash"
  "Model selected by `my/llm-use-llmproxy' without a prefix argument."
  :type 'string)

(defcustom my/llm-model-capabilities nil
  "Optional alist of (MODEL-NAME . PLIST) capabilities for gateway models.
Each MODEL-NAME is a string and PLIST uses gptel model properties such as
`:tool-use' or `:vision'."
  :type '(alist :key-type string :value-type plist))

(defvar my/llm-backend nil)
(defvar-local my/llm-previous-selection nil)

(defun my/llm--models (ids)
  "Convert catalog IDS to gptel model specifications."
  (mapcar (lambda (id)
            (let ((sym (intern id))
                  (props (alist-get id my/llm-model-capabilities nil nil #'equal)))
              (if props (cons sym props) sym)))
          (delete-dups (copy-sequence ids))))

(defun my/llm--transport (original fsm)
  "Select the secret-free curl wrapper only for a gateway request."
  (if (and my/llm-backend (eq (plist-get (gptel-fsm-info fsm) :backend) my/llm-backend))
      (let ((gptel-use-curl my/llm-curl) (gptel-curl-extra-args nil) (gptel-proxy "")
            (default-directory (expand-file-name "~/")))
        (funcall original fsm))
    (funcall original fsm)))

(defun my/llm-refresh-models ()
  "Refresh the llmproxy catalog without changing another backend."
  (interactive)
  (require 'gptel)
  (require 'gptel-openai)
  (let* ((default-directory (expand-file-name "~/"))
         (ids (with-temp-buffer
                (unless (eq 0 (call-process my/llm-curl nil t nil "models"))
                  (user-error "llmproxy unavailable; check the gateway and llmproxy-emacs credentials"))
                (goto-char (point-min))
                (mapcar (lambda (row) (alist-get 'id row))
                        (alist-get 'data (json-parse-buffer :object-type 'alist :array-type 'list)))))
         (models (gptel--process-models (my/llm--models ids))))
    (unless models (user-error "Empty llmproxy catalog"))
    (if my/llm-backend
        (setf (gptel-backend-models my/llm-backend) models)
      (setq my/llm-backend
            (gptel-make-openai "llmproxy" :host my/llm-host :protocol my/llm-protocol
                               :endpoint "/v1/chat/completions" :stream t
                               :header nil :key nil :models models)))
    (advice-add 'gptel-curl-get-response :around #'my/llm--transport)
    (when (called-interactively-p 'interactive) (message "llmproxy: %d IDs" (length ids)))
    (length ids)))

(defun my/llm-use-llmproxy (&optional model)
  "Use llmproxy in this buffer. With a prefix, choose a MODEL."
  (interactive (list current-prefix-arg))
  (unless my/llm-backend (my/llm-refresh-models))
  (unless gptel-use-curl (user-error "llmproxy requires gptel curl transport"))
  (let* ((models (gptel-backend-models my/llm-backend))
         (choice (cond ((null model) (or (intern-soft my/llm-default-model) (car models)))
                       ((symbolp model) model)
                       (t (intern (completing-read "Gateway model: " models nil t))))))
    (unless (memq choice models) (user-error "Model not in gateway catalog"))
    (unless (eq gptel-backend my/llm-backend)
      (setq my/llm-previous-selection (cons gptel-backend gptel-model)))
    (setq-local gptel-backend my/llm-backend gptel-model choice)
    (message "llmproxy: %s (current buffer)" choice)))

(defun my/llm-use-previous-backend ()
  "Restore this buffer's previous non-llmproxy backend and model."
  (interactive)
  (let ((previous my/llm-previous-selection))
    (unless (and (consp previous) (car previous))
      (user-error "No previous gptel backend recorded for this buffer"))
    (let* ((backend (car previous))
           (models (gptel-backend-models backend))
           (model (cdr previous)))
      (setq-local gptel-backend backend
                  gptel-model (or (and (memq model models) model) (car models))))
    (message "gptel: restored %s (%s)" gptel-backend gptel-model)))

(defun my/llm-use-exhub ()
  "Restore this buffer's previous backend (kept for compatibility with `my/llm-use-previous-backend')."
  (interactive)
  (my/llm-use-previous-backend))

(provide 'my-llmproxy)
;;; my-llmproxy.el ends here
