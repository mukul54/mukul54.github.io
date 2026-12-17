"""RL post-training from scratch: GPT-2 in plain PyTorch plus PPO, GRPO and friends.

No RL library is used. Run `python rl_llm.py` to train every algorithm on a toy task.
"""
# [[imports]]
import copy
import math
from dataclasses import dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F
# [[/imports]]


# [[gpt2]]
@dataclass
class GPTConfig:
    vocab_size: int = 50257
    block_size: int = 1024
    n_layer: int = 12
    n_head: int = 12
    n_embd: int = 768


class Attention(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.n_head = c.n_head
        self.c_attn = nn.Linear(c.n_embd, 3 * c.n_embd)
        self.c_proj = nn.Linear(c.n_embd, c.n_embd)

    def forward(self, x):
        B, T, C = x.shape
        q, k, v = self.c_attn(x).split(C, dim=2)
        q, k, v = (t.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
                   for t in (q, k, v))
        y = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        return self.c_proj(y.transpose(1, 2).reshape(B, T, C))


class MLP(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.c_fc = nn.Linear(c.n_embd, 4 * c.n_embd)
        self.c_proj = nn.Linear(4 * c.n_embd, c.n_embd)

    def forward(self, x):
        return self.c_proj(F.gelu(self.c_fc(x), approximate="tanh"))


class Block(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.ln_1, self.attn = nn.LayerNorm(c.n_embd), Attention(c)
        self.ln_2, self.mlp = nn.LayerNorm(c.n_embd), MLP(c)

    def forward(self, x):
        x = x + self.attn(self.ln_1(x))
        return x + self.mlp(self.ln_2(x))


class GPT(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.c = c
        self.wte = nn.Embedding(c.vocab_size, c.n_embd)
        self.wpe = nn.Embedding(c.block_size, c.n_embd)
        self.h = nn.ModuleList(Block(c) for _ in range(c.n_layer))
        self.ln_f = nn.LayerNorm(c.n_embd)
        self.lm_head = nn.Linear(c.n_embd, c.vocab_size, bias=False)
        self.lm_head.weight = self.wte.weight              # weight tying, as in GPT-2
        self.apply(self._init)

    @staticmethod
    def _init(m):
        if isinstance(m, (nn.Linear, nn.Embedding)):
            nn.init.normal_(m.weight, std=0.02)
        if isinstance(m, nn.Linear) and m.bias is not None:
            nn.init.zeros_(m.bias)

    def forward(self, idx):
        x = self.wte(idx) + self.wpe(torch.arange(idx.size(1), device=idx.device))
        for block in self.h:
            x = block(x)
        x = self.ln_f(x)
        return self.lm_head(x), x                          # logits, final hidden states


def load_hf_weights(model, hf_state_dict):
    """Copy OpenAI GPT-2 weights (via Hugging Face) into the model above."""
    conv1d = ("attn.c_attn.weight", "attn.c_proj.weight",
              "mlp.c_fc.weight", "mlp.c_proj.weight")
    mine = model.state_dict()
    for k in mine:
        if k == "lm_head.weight":
            continue
        w = hf_state_dict["transformer." + k]
        mine[k].copy_(w.t() if k.endswith(conv1d) else w)  # HF Conv1D is [in, out]
    return model
# [[/gpt2]]


# [[toy]]
EQ, EOS, VOCAB = 10, 11, 12          # tokens 0-9 are digits
K = 4                                # digits per prompt


def make_prompts(n, gen=None):
    digits = torch.randint(0, 10, (n, K), generator=gen)
    return torch.cat([digits, torch.full((n, 1), EQ)], 1)            # e.g. 1 2 3 4 =


def target_of(prompt):
    eos = torch.full((len(prompt), 1), EOS)
    return torch.cat([prompt[:, :K].flip(1), eos], 1)                 # 4 3 2 1 EOS


def reward_fn(prompt, resp):
    """Verifiable reward: 1 if the response is the reversed digits followed by EOS."""
    return (resp[:, :K + 1] == target_of(prompt)).all(1).float()


def sft_batch(n, p_noise=0.4):
    """Demonstrations of mixed quality: with probability p_noise one digit is wrong."""
    prompt = make_prompts(n)
    resp = target_of(prompt)
    bad = torch.rand(n) < p_noise
    pos = torch.randint(0, K, (n,))
    wrong = (resp[torch.arange(n), pos] + torch.randint(1, 10, (n,))) % 10
    resp[bad, pos[bad]] = wrong[bad]
    return prompt, resp


def pair_batch(n):
    """Preference pairs: the correct answer is chosen, a corrupted one is rejected."""
    prompt = make_prompts(n)
    chosen = target_of(prompt)
    rejected = chosen.clone()
    pos = torch.randint(0, K, (n,))
    rows = torch.arange(n)
    rejected[rows, pos] = (chosen[rows, pos] + torch.randint(1, 10, (n,))) % 10
    return prompt, chosen, rejected


def sft_train(model, steps=1500, bs=128, lr=3e-3):
    opt = torch.optim.AdamW(model.parameters(), lr=lr)
    for _ in range(steps):
        prompt, resp = sft_batch(bs)
        full = torch.cat([prompt, resp], 1)
        logits, _ = model(full[:, :-1])
        loss = F.cross_entropy(logits[:, K:].reshape(-1, VOCAB), resp.reshape(-1))
        opt.zero_grad(); loss.backward(); opt.step()
    return model
# [[/toy]]


# [[rollout]]
@torch.no_grad()
def generate(model, prompt, max_new=K + 3, greedy=False):
    """Sample responses token by token. Returns tokens [B, L] and a mask [B, L] that is 1
    up to and including the first EOS."""
    seq, done = prompt, torch.zeros(len(prompt), dtype=torch.bool)
    mask = []
    for _ in range(max_new):
        logits = model(seq)[0][:, -1]
        probs = F.softmax(logits, -1)
        nxt = logits.argmax(-1) if greedy else torch.multinomial(probs, 1).squeeze(1)
        nxt = torch.where(done, torch.full_like(nxt, EOS), nxt)  # pad with EOS after finishing
        mask.append((~done).float())
        done = done | (nxt == EOS)
        seq = torch.cat([seq, nxt[:, None]], 1)
    return seq[:, prompt.size(1):], torch.stack(mask, 1)


def token_logprobs(model, prompt, resp):
    """log pi(y_t | x, y_<t) for every response token, shape [B, L]."""
    full = torch.cat([prompt, resp], 1)
    logits, _ = model(full[:, :-1])
    logp = F.log_softmax(logits[:, prompt.size(1) - 1:], -1)
    return logp.gather(-1, resp[..., None]).squeeze(-1)


@torch.no_grad()
def collect(policy, ref, prompts, G=1, with_greedy=False):
    """Sample G responses per prompt and gather everything the algorithms need."""
    prompt = prompts.repeat_interleave(G, 0)
    resp, mask = generate(policy, prompt)
    out = dict(prompt=prompt, resp=resp, mask=mask, reward=reward_fn(prompt, resp),
               old_logp=token_logprobs(policy, prompt, resp),
               ref_logp=token_logprobs(ref, prompt, resp))
    if with_greedy:                                                   # for ReMax
        g, _ = generate(policy, prompt, greedy=True)
        out["greedy_reward"] = reward_fn(prompt, g)
    return out


def kl_k3(logp, ref_logp):
    """Unbiased, non-negative per-token KL estimator used by GRPO."""
    d = ref_logp - logp
    return d.exp() - d - 1
# [[/rollout]]


# [[reward_model]]
class RewardModel(nn.Module):
    """GPT body + a linear layer mapping the last response token's hidden state to a score."""
    def __init__(self, gpt):
        super().__init__()
        self.gpt, self.head = gpt, nn.Linear(gpt.c.n_embd, 1)

    def forward(self, prompt, resp, mask):
        _, h = self.gpt(torch.cat([prompt, resp], 1))
        last = prompt.size(1) + mask.sum(1).long() - 1  # index of the last real token
        return self.head(h[torch.arange(len(h)), last]).squeeze(-1)


def bradley_terry_loss(r_chosen, r_rejected):
    return -F.logsigmoid(r_chosen - r_rejected).mean()


def rm_train(rm, steps=300, bs=128, lr=1e-3):
    opt = torch.optim.AdamW(rm.parameters(), lr=lr)
    ones = torch.ones(bs, K + 1)  # every pair has the same length
    for _ in range(steps):
        prompt, chosen, rejected = pair_batch(bs)
        loss = bradley_terry_loss(rm(prompt, chosen, ones), rm(prompt, rejected, ones))
        opt.zero_grad(); loss.backward(); opt.step()
    return rm
# [[/reward_model]]


# [[advantages]]
def per_token_rewards(logp, ref_logp, R, mask, beta):
    """PPO-style reward: -beta * log-ratio per token, plus the score R on the last token."""
    r = -beta * (logp - ref_logp) * mask
    r[torch.arange(len(r)), mask.sum(1).long() - 1] += R
    return r


def gae(r, v, mask, gamma=1.0, lam=0.95):
    """Generalized advantage estimation. r, v, mask: [B, L]; value after the last token is 0."""
    shift = lambda x: torch.cat([x[:, 1:], torch.zeros_like(x[:, :1])], 1)   # x_{t+1}
    v_next = shift(v) * shift(mask)
    delta = (r + gamma * v_next - v) * mask
    adv, last = torch.zeros_like(r), torch.zeros(len(r))
    for t in reversed(range(r.size(1))):
        nxt = mask[:, t + 1] if t + 1 < r.size(1) else torch.zeros(len(r))
        last = delta[:, t] + gamma * lam * last * nxt
        adv[:, t] = last
    return adv


def whiten(x, mask):
    n = mask.sum()
    mean = (x * mask).sum() / n
    var = (((x - mean) * mask) ** 2).sum() / n
    return (x - mean) * mask / (var.sqrt() + 1e-6)


def grpo_advantage(R, G, use_std=True):
    g = R.view(-1, G)
    a = g - g.mean(1, keepdim=True)
    if use_std:
        a = a / (g.std(1, unbiased=False, keepdim=True) + 1e-6)  # use_std=False gives Dr. GRPO
    return a.view(-1)


def rloo_advantage(R, G):
    g = R.view(-1, G)
    others = (g.sum(1, keepdim=True) - g) / (G - 1)                   # mean of the other G-1
    return (g - others).view(-1)


def remax_advantage(R, R_greedy):
    return R - R_greedy  # baseline = greedy response's reward


def reinforce_pp_advantage(r_tok, mask):
    """Return-to-go of the per-token rewards, normalized over the whole batch. No critic."""
    ret = r_tok.flip(1).cumsum(1).flip(1) * mask
    return whiten(ret, mask)
# [[/advantages]]


# [[losses]]
def policy_loss(logp, old_logp, adv, mask, eps_low=0.2, eps_high=0.2,
                norm="sample", max_len=2048):
    """Clipped surrogate. adv: [B] (one advantage per response) or [B, L] (per token)."""
    ratio = (logp - old_logp).exp()
    a = adv if adv.dim() == 2 else adv[:, None]
    obj = torch.minimum(ratio * a, ratio.clamp(1 - eps_low, 1 + eps_high) * a) * mask
    if norm == "sample":                                              # GRPO
        return -(obj.sum(1) / mask.sum(1)).mean()
    if norm == "token":                                               # DAPO
        return -obj.sum() / mask.sum()
    if norm == "const":                                               # Dr. GRPO
        return -(obj.sum(1) / max_len).mean()


def reinforce_loss(logp, adv, mask):
    """Plain policy gradient (ReMax, RLOO): no ratio, no clipping, one step per batch."""
    return -((adv[:, None] * logp * mask).sum(1) / mask.sum(1)).mean()


def cispo_loss(logp, old_logp, adv, mask, eps_high=0.28):
    """Clip the importance weight, stop its gradient, keep log pi's gradient for every token."""
    w = (logp - old_logp).exp().clamp(max=1 + eps_high).detach()
    return -(w * adv[:, None] * logp * mask).sum() / mask.sum()


def gspo_loss(logp, old_logp, adv, mask, eps_low=3e-4, eps_high=4e-4):
    """One importance ratio per response: the geometric mean of its token ratios."""
    s = ((logp - old_logp) * mask).sum(1) / mask.sum(1)
    s = s.exp()
    obj = torch.minimum(s * adv, s.clamp(1 - eps_low, 1 + eps_high) * adv)
    return -obj.mean()


def value_loss(v, returns, mask):
    return 0.5 * (((v - returns) ** 2) * mask).sum() / mask.sum()


def soft_overlong_penalty(length, max_len, buffer):
    """DAPO soft punishment: 0 within the limit, then down to -1 across `buffer` tokens."""
    return ((max_len - buffer - length) / buffer).clamp(-1.0, 0.0)
# [[/losses]]


# [[dpo]]
def seq_logp(logp, mask):
    return (logp * mask).sum(1)


def dpo_loss(pi_w, pi_l, ref_w, ref_l, beta=0.1):
    margin = beta * ((pi_w - ref_w) - (pi_l - ref_l))
    return -F.logsigmoid(margin).mean()


def ipo_loss(pi_w, pi_l, ref_w, ref_l, beta=0.1):
    margin = (pi_w - ref_w) - (pi_l - ref_l)
    return ((margin - 1 / (2 * beta)) ** 2).mean()


def simpo_loss(pi_w, pi_l, len_w, len_l, beta=2.0, gamma=1.0):
    """Reference-free: average log-probability per token as the implicit reward."""
    return -F.logsigmoid(beta * (pi_w / len_w - pi_l / len_l) - gamma).mean()


def kto_loss(pi, ref, desirable, beta=0.1):
    """Unpaired labels. desirable: bool [B]. z is a batch estimate of the KL (simplified)."""
    r = pi - ref
    z = r.mean().clamp(min=0).detach()
    good, bad = 1 - torch.sigmoid(beta * (r - z)), 1 - torch.sigmoid(beta * (z - r))
    return torch.where(desirable, good, bad).mean()


def dpo_train(policy, ref, steps=100, bs=64, lr=2e-4, beta=0.1):
    opt = torch.optim.AdamW(policy.parameters(), lr=lr)
    for _ in range(steps):
        prompt, chosen, rejected = pair_batch(bs)
        ones = torch.ones(bs, K + 1)
        pi_w, pi_l = (seq_logp(token_logprobs(policy, prompt, y), ones)
                      for y in (chosen, rejected))
        with torch.no_grad():
            ref_w, ref_l = (seq_logp(token_logprobs(ref, prompt, y), ones)
                            for y in (chosen, rejected))
        loss = dpo_loss(pi_w, pi_l, ref_w, ref_l, beta)
        opt.zero_grad(); loss.backward(); opt.step()
    return policy
# [[/dpo]]


# [[critic]]
class ValueModel(nn.Module):
    """The PPO critic: a GPT body with a scalar head. Returns V(s_t) for t = 0..L-1,
    where s_t is the prompt plus the first t response tokens."""
    def __init__(self, gpt):
        super().__init__()
        self.gpt, self.head = gpt, nn.Linear(gpt.c.n_embd, 1)

    def forward(self, prompt, resp):
        _, h = self.gpt(torch.cat([prompt, resp], 1)[:, :-1])
        return self.head(h[:, prompt.size(1) - 1:]).squeeze(-1)
# [[/critic]]


# [[train]]
@torch.no_grad()
def evaluate(policy, n=512, greedy=False, seed=123):
    prompts = make_prompts(n, torch.Generator().manual_seed(seed))
    resp, _ = generate(policy, prompts, greedy=greedy)
    return reward_fn(prompts, resp).mean().item()


def rl_train(algo, policy, ref, steps=60, n_prompts=64, G=8, epochs=2, mb=128, lr=2e-4,
             beta=0.0, critic=None, log=None):
    """algo: ppo | reinforce_pp | remax | rloo | grpo | dr_grpo | dapo | cispo | gspo"""
    if algo in ("ppo", "reinforce_pp", "remax"):
        G, n_prompts = 1, n_prompts * G  # no groups; same samples per step
    opt = torch.optim.AdamW(policy.parameters(), lr=lr)
    if critic is not None:
        copt = torch.optim.AdamW(critic.parameters(), lr=lr * 5)
    for step in range(steps):
        ro = collect(policy, ref, make_prompts(n_prompts), G, with_greedy=(algo == "remax"))
        R, mask = ro["reward"], ro["mask"]
        tok_adv = None
        if algo == "ppo":
            r_tok = per_token_rewards(ro["old_logp"], ro["ref_logp"], R, mask, beta)
            with torch.no_grad():
                v = critic(ro["prompt"], ro["resp"]) * mask
            tok_adv = gae(r_tok, v, mask)
            returns = tok_adv + v
            tok_adv = whiten(tok_adv, mask)
        elif algo == "reinforce_pp":
            r_tok = per_token_rewards(ro["old_logp"], ro["ref_logp"], R, mask, beta)
            tok_adv = reinforce_pp_advantage(r_tok, mask)
        elif algo == "remax":
            adv = remax_advantage(R, ro["greedy_reward"])
        elif algo == "rloo":
            adv = rloo_advantage(R, G)
        elif algo in ("dr_grpo",):
            adv = grpo_advantage(R, G, use_std=False)
        else:  # grpo, dapo, cispo, gspo
            adv = grpo_advantage(R, G, use_std=True)

        keep = torch.ones(len(R), dtype=torch.bool)
        if algo == "dapo":  # dynamic sampling: drop all-right / all-wrong groups
            keep = (R.view(-1, G).std(1) > 0).repeat_interleave(G)
            if keep.sum() == 0:
                continue
        idx_all = keep.nonzero().squeeze(1)

        for _ in range(1 if algo in ("remax", "rloo") else epochs):
            for idx in idx_all[torch.randperm(len(idx_all))].split(mb):
                p, y, m = ro["prompt"][idx], ro["resp"][idx], mask[idx]
                logp, old = token_logprobs(policy, p, y), ro["old_logp"][idx]
                if algo in ("ppo", "reinforce_pp"):
                    loss = policy_loss(logp, old, tok_adv[idx], m)
                elif algo in ("remax", "rloo"):
                    loss = reinforce_loss(logp, adv[idx], m)
                elif algo == "cispo":
                    loss = cispo_loss(logp, old, adv[idx], m)
                elif algo == "gspo":
                    loss = gspo_loss(logp, old, adv[idx], m)
                elif algo == "dr_grpo":
                    loss = policy_loss(logp, old, adv[idx], m, norm="const", max_len=m.size(1))
                elif algo == "dapo":
                    loss = policy_loss(logp, old, adv[idx], m, eps_high=0.28, norm="token")
                else:                                                 # grpo
                    loss = policy_loss(logp, old, adv[idx], m)
                    if beta > 0:
                        kl = (kl_k3(logp, ro["ref_logp"][idx]) * m).sum(1) / m.sum(1)
                        loss = loss + beta * kl.mean()
                opt.zero_grad(); loss.backward()
                nn.utils.clip_grad_norm_(policy.parameters(), 1.0); opt.step()
                if algo == "ppo":
                    vl = value_loss(critic(p, y), returns[idx], m)
                    copt.zero_grad(); vl.backward(); copt.step()
        if log and (step + 1) % 10 == 0:
            log(algo, step + 1, R.mean().item())
    return policy
# [[/train]]


def tiny_gpt():
    return GPT(GPTConfig(vocab_size=VOCAB, block_size=16, n_layer=2, n_head=4, n_embd=64))


if __name__ == "__main__":
    import sys
    torch.manual_seed(0)
    base = sft_train(tiny_gpt())
    print(f"after SFT on noisy demonstrations: sampled accuracy {evaluate(base):.3f}, greedy {evaluate(base, greedy=True):.3f}")
    rm = rm_train(RewardModel(copy.deepcopy(base)))
    p, c, r = pair_batch(1000)
    ones = torch.ones(1000, K + 1)
    print(f"reward model: held-out pair accuracy {(rm(p, c, ones) > rm(p, r, ones)).float().mean():.3f}")
    for name, fn in (("dpo", lambda pol, ref: dpo_train(pol, ref)),):
        torch.manual_seed(1)
        policy, ref = copy.deepcopy(base), copy.deepcopy(base).requires_grad_(False)
        fn(policy, ref)
        print(f"{name:13s} sampled accuracy {evaluate(policy):.3f}   greedy {evaluate(policy, greedy=True):.3f}")
    algos = sys.argv[1:] or ["ppo", "reinforce_pp", "remax", "rloo", "grpo", "dr_grpo", "dapo", "cispo", "gspo"]
    for algo in algos:
        torch.manual_seed(1)
        policy, ref = copy.deepcopy(base), copy.deepcopy(base).requires_grad_(False)
        critic = ValueModel(copy.deepcopy(base)) if algo == "ppo" else None
        rl_train(algo, policy, ref, critic=critic, beta=0.04 if algo == "grpo" else 0.0)
        print(f"{algo:13s} sampled accuracy {evaluate(policy):.3f}   greedy {evaluate(policy, greedy=True):.3f}")
