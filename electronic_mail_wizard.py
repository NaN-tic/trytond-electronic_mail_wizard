# This file is part electronic_mail_wizard module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import re
from email.message import EmailMessage
from html import escape
from uuid import uuid4

from bs4 import BeautifulSoup
import bleach

import trytond.config as config
from trytond.model import ModelView, fields
from trytond.modules.electronic_mail.utils import render_email
from trytond.pool import Pool
from trytond.pyson import Eval
from trytond.tools import grouped_slice
from trytond.transaction import Transaction
from trytond.wizard import Wizard, StateTransition, StateView, Button
from trytond.i18n import gettext
from trytond.exceptions import UserError


# Determines max connections to database used for the mail send thread
MAX_DB_CONNECTION = config.getint('database', 'max_connections', default=50)
MAX_ATTACHMENT_SIZE = config.getint('email', 'max_attachment_size',
    default=26214400)


def _richtext(html):
    """Use the subset understood by the Tryton rich text widget."""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.find_all(['script', 'style', 'iframe', 'object']):
        tag.decompose()
    for tag in soup.find_all(['p', 'strong', 'em', 'li', 'blockquote',
            'h1', 'h2', 'h3', 'h4', 'h5', 'h6']):
        if tag.name.startswith('h'):
            tag.wrap(soup.new_tag('div'))
            tag.name = 'b'
            continue
        if tag.name == 'li':
            tag.insert(0, '• ')
        tag.name = {'strong': 'b', 'em': 'i'}.get(tag.name, 'div')
    return bleach.clean(str(soup), tags={'div', 'br', 'b', 'i', 'u', 'font'},
        attributes={'div': ['align'], 'font': ['face', 'size', 'color']},
        strip=True)


def _batch_body(template):
    source = template.markdown or ''
    if (template.engine == 'python' or '{%' in source
            or (template.engine == 'genshi' and re.search(
                    r'(?m)^\s*#[a-z]', source))):
        # A loop or conditional must remain a single per-record block.
        token = '⟦%s⟧' % escape(template.name, quote=False)
        return token, {token: source}
    # Keep Markdown and HTML parsers away from expressions (e.g. filters
    # containing '<' or underscores). Only restore them as visible text.
    pattern = (r'\{\{.*?\}\}' if template.engine == 'jinja2'
        else r'\$\{.*?\}|\$[\w.]+')
    tokens = {}

    def protect(match):
        key = uuid4().hex
        tokens[key] = match[0]
        return key

    source = re.sub(pattern, protect, source, flags=re.DOTALL)
    html = _richtext(template._markdown_to_html(source))
    expressions = {}
    for key, expression in tokens.items():
        label = escape(expression, quote=False)
        html = html.replace(key, label)
        expressions[label] = expression
    return html, expressions


class TemplateEmailAttachment(ModelView):
    'Template Email Attachment'
    __name__ = 'electronic.mail.wizard.templateemail.attachment'

    name = fields.Char('Name')
    data = fields.Binary('Data', filename='name')

    @fields.depends('data')
    def on_change_data(self):
        size = len(self.data or '')
        if size and size >= MAX_ATTACHMENT_SIZE:
            self.data = None
            self.name = None


class TemplateEmailStart(ModelView):
    'Template Email Start'
    __name__ = 'electronic.mail.wizard.templateemail.start'

    from_ = fields.Char('From', readonly=True)
    sender = fields.Char('Sender')
    to = fields.Char('To', required=True)
    cc = fields.Char('CC')
    bcc = fields.Char('BCC')
    use_tmpl_fields = fields.Boolean('Use template fields')
    subject = fields.Char('Subject',
        states={
            'readonly': Eval('use_tmpl_fields', False),
            })
    body = fields.Text('Body',
        states={
            'readonly': Eval('use_tmpl_fields', False),
            })
    preview = fields.Text('Preview', readonly=True)
    total = fields.Integer('Total', readonly=True,
        help='Total emails to send')
    message_id = fields.Char('Message-ID')
    in_reply_to = fields.Char('In Repply To')
    references = fields.Char('In Repply To')
    template = fields.Many2One("electronic.mail.template", 'Template')
    attachments = fields.One2Many(
        'electronic.mail.wizard.templateemail.attachment', None,
        'Attachments', help="Attchments from user computer.")
    origin = fields.Reference('Origin', selection='get_origin')
    origin_attachments = fields.Many2Many('ir.attachment', None, None,
        'Origin Attachments', domain=[
            ('resource', '=', Eval('origin', -1))
                ])

    @fields.depends('body', 'template', 'use_tmpl_fields')
    def on_change_with_preview(self, name=None):
        pool = Pool()
        template = self.template
        context = Transaction().context
        ids = context.get('active_ids')
        if not template or not ids:
            return _richtext(self.body or '')
        record = pool.get(template.model.name)(ids[0])
        language = context.get('language')
        if template.language:
            language = template.eval(template.language, record)
        with Transaction().set_context(language=language):
            template = pool.get('electronic.mail.template')(template.id)
            markdown = self.render_body(template, record, len(ids) > 1)
            html = template._markdown_to_html(
                template._append_signature(markdown))
        if not html:
            return ''
        message = EmailMessage()
        message.set_content('<html><body>%s</body></html>' % html,
            subtype='html')
        return _richtext(render_email(message))

    def render_body(self, template, record, batch):
        if self.use_tmpl_fields:
            return template.eval_markdown(template.markdown, record)
        if batch:
            original, expressions = _batch_body(template)
            if self.body == original:
                return template.eval_markdown(template.markdown, record)
        else:
            expressions = {}
            source = template.eval_markdown(template.markdown, record)
            if self.body == _richtext(template._markdown_to_html(source)):
                return source

        # Only the original template can supply expressions. Substitute them
        # once, so neither the draft nor a record value can introduce code.
        html = _richtext(self.body or '')
        if expressions:
            def substitute(match):
                if match[0].startswith('<'):
                    return match[0]  # Leave HTML attributes alone.
                source = expressions[match[0]]
                value = template.eval_markdown(source, record)
                if source == template.markdown:
                    return template._markdown_to_html(value)
                return escape(value or '', quote=False)

            html = re.sub(r'<[^>]*>|' + '|'.join(map(re.escape, expressions)),
                substitute, html)
        # A block keeps literal Markdown punctuation in the visual draft.
        return '<div>%s</div>' % html if html else ''

    @staticmethod
    def default_use_tmpl_fields():
        return True

    @classmethod
    def _get_origin(cls):
        pool = Pool()
        Template = pool.get('electronic.mail.template')
        templates = Template.search([])
        return list(set([t.model.name for t in templates]))

    @classmethod
    def get_origin(cls):
        pool = Pool()
        Model = pool.get('ir.model')
        get_name = Model.get_name
        models = cls._get_origin()
        return [(None, '')] + [(m, get_name(m)) for m in models]


class TemplateEmailResult(ModelView):
    'Template Email Result'
    __name__ = 'electronic.mail.wizard.templateemail.result'

    name = fields.Char('Name', help='Name of Header Field')


class GenerateTemplateEmail(Wizard):
    "Generate Email from template"
    __name__ = "electronic_mail_wizard.templateemail"

    start = StateView('electronic.mail.wizard.templateemail.start',
        'electronic_mail_wizard.templateemail_start', [
            Button('Cancel', 'end', 'tryton-cancel'),
            Button('Send', 'send', 'tryton-ok'),
            ])
    send = StateTransition()

    def default_start(self, fields):
        pool = Pool()
        Wizard = pool.get('ir.action.wizard')
        context = Transaction().context
        active_ids = context.get('active_ids', [])
        if not active_ids:
            return {}

        default = self.render_fields(self.__name__)
        if len(active_ids) >= 2:
            default['use_tmpl_fields'] = True
        else:
            action_id = context.get('action_id', None)
            wizard = Wizard(action_id)
            template = wizard.template[0] if wizard.template else None
            if not template:
                raise UserError(gettext(
                    'electronic_mail_wizard.template_deleted'))

            default['use_tmpl_fields'] = False
            default['origin'] = "%s,%s" % (template.model.name, active_ids[0])
        return default

    def transition_send(self):
        context = Transaction().context
        active_ids = context.get('active_ids', [])
        if not active_ids:
            return 'end'

        self.render_and_send()
        return 'end'

    def render_fields(self, name):
        '''Get the fields before render and return a dicc
        :param name: Str ir.action.wizard
        :return: dicc
        '''
        pool = Pool()
        Wizard = pool.get('ir.action.wizard')
        Template = pool.get('electronic.mail.template')

        context = Transaction().context
        active_ids = context.get('active_ids')
        action_id = context.get('action_id', None)
        wizard = Wizard(action_id)
        template = wizard.template[0] if wizard.template else None
        if not template:
            raise UserError(gettext(
                'electronic_mail_wizard.template_deleted'))
        total = len(active_ids)

        record = pool.get(template.model.name)(active_ids[0])
        # load data in language when send a record
        if template.language:
            language = template.eval(template.language, record)
        else:
            language = Transaction().context.get('language')

        with Transaction().set_context(language=language):
            template = Template(template.id)

            default = {}
            default['template'] = template.id
            default['total'] = total
            if total > 1:  # show fields with tags
                default['from_'] = template.from_
                default['message_id'] = template.message_id
                if template.in_reply_to:
                    default['in_reply_to'] = template.in_reply_to
                if template.references:
                    default['references'] = template.references
                if template.sender:
                    default['sender'] = template.sender
                default['to'] = template.to
                if template.cc:
                    default['cc'] = template.cc
                if template.bcc:
                    default['bcc'] = template.bcc
                default['subject'] = template.subject
                default['body'], _ = _batch_body(template)
            else:
                # Show fields with rendered tags and using template's language
                record = pool.get(template.model.name)(active_ids[0])
                default['from_'] = template.eval(template.from_, record)
                default['message_id'] = template.eval(template.message_id, record)
                if template.in_reply_to:
                    default['in_reply_to'] = template.eval(template.in_reply_to,
                        record)
                if template.references:
                    default['references'] = template.eval(template.references,
                        record)
                if template.sender:
                    default['sender'] = template.eval(template.sender, record)
                default['to'] = template.eval(template.to, record)
                if template.cc:
                    default['cc'] = template.eval(template.cc, record)
                if template.bcc:
                    default['bcc'] = template.eval(template.bcc, record)
                default['subject'] = template.eval(template.subject, record)
                source = template.eval_markdown(template.markdown, record)
                default['body'] = _richtext(template._markdown_to_html(source))
        return default

    def render_and_send(self):
        pool = Pool()
        Template = pool.get('electronic.mail.template')
        ElectronicEmail = pool.get('electronic.mail')

        template = self.start.template
        if not template:
            raise UserError(gettext(
                'electronic_mail_wizard.template_deleted'))

        records = Transaction().context.get('active_ids')
        for sub_records in grouped_slice(records, MAX_DB_CONNECTION):
            for active_id in sub_records:
                record = pool.get(template.model.name)(active_id)
                # load data in language when send a record
                if template.language:
                    language = template.eval(template.language, record)
                else:
                    language = Transaction().context.get('language')

                with Transaction().set_context(language=language):
                    template = Template(template.id)
                values = {
                    'from_': self.start.from_,
                    'sender': self.start.sender,
                    'to': self.start.to,
                    'cc': self.start.cc,
                    'bcc': self.start.bcc,
                    'message_id': self.start.message_id,
                    'in_reply_to': self.start.in_reply_to,
                    'references': self.start.references,
                    'template': template.id,
                    }
                values['subject'] = (template.subject
                    if self.start.use_tmpl_fields else self.start.subject)

                attachments = []
                for attachment in (self.start.attachments
                        + self.start.origin_attachments):
                    if attachment.data:
                        attachments.append({
                            'name': attachment.name,
                            'data': attachment.data,
                            })

                with Transaction().set_context(language=language):
                    values['rendered_body'] = self.start.render_body(
                        template, record, len(records) > 1)
                    mail_message = Template.render(template, record, values,
                        extra_attachments=attachments)

                electronic_mail = ElectronicEmail.create_from_mail(mail_message,
                    template.mailbox.id, record)
                if not electronic_mail:
                    continue
                electronic_mail.template = template
                electronic_mail.save()

                # call send_mail button. _send_mail is the queue
                ElectronicEmail.send_mail([electronic_mail])
