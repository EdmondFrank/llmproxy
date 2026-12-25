;;; my-llmproxy.el --- Opt-in llmproxy backend for gptel -*- lexical-binding: t; -*-
(require 'cl-lib)
(require 'json)
(require 'subr-x)
(defvar gptel-model)
(defvar gptel-backend)
(defvar gptel-use-curl)
(defvar gptel--known-backends)
(defvar gptel-curl-extra-args)
(defvar gptel-proxy)
(defvar my/llm-backend nil)
(defvar-local my/llm-previous-model nil)
(defconst my/llm-curl (expand-file-name "~/.local/bin/llmproxy-emacs-curl"))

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
         (models (exhub-models--with-capabilities ids)))
    (unless models (user-error "Empty llmproxy catalog"))
    (if my/llm-backend
        (setf (gptel-backend-models my/llm-backend) (gptel--process-models models))
      (setq my/llm-backend
            (gptel-make-openai "llmproxy" :host "127.0.0.1:9071" :protocol "http"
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
         (choice (cond ((null model) 'qwen3.6-flash)
                       ((symbolp model) model)
                       (t (intern (completing-read "Gateway model: " models nil t))))))
    (unless (memq choice models) (user-error "Model not in gateway catalog"))
    (unless (eq gptel-backend my/llm-backend) (setq my/llm-previous-model gptel-model))
    (setq-local gptel-backend my/llm-backend gptel-model choice)
    (message "llmproxy: %s (current buffer)" choice)))

(defun my/llm-use-exhub ()
  "Return this buffer to the existing ExHub backend."
  (interactive)
  (require 'gptel)
  (let* ((backend (or (cdr (assoc "Exhub api" gptel--known-backends))
                      (user-error "ExHub gptel backend not registered")))
         (models (gptel-backend-models backend)))
    (setq-local gptel-backend backend
                gptel-model (or (car (memq my/llm-previous-model models))
                                (car (memq (default-value 'gptel-model) models))
                                (car models)))
    (message "ExHub: %s (current buffer)" gptel-model)))

(provide 'my-llmproxy)
;;; my-llmproxy.el ends here
