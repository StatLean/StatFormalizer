# Prior-averaged coverage of a Bayesian credible set

Let $\Theta$ be a nonempty standard Borel space and $\mathcal X$ a measurable
space. Consider a Bayesian experiment with probability prior $\pi$ on
$\Theta$ and a Markov sampling kernel $K$ from $\Theta$ to $\mathcal X$.
Write $P$ for the joint law of $(\theta,X)$, $m$ for the prior predictive
law of $X$, and $\Pi_x$ for the posterior distribution of $\theta$ given $X=x$.

## Proposition 1

Fix $\gamma \in [0,1]$. Suppose the family of sets $C(x)\subseteq\Theta$
has a measurable graph
$G=\{(\theta,x)\in\Theta\times\mathcal X:\theta\in C(x)\}$.
If $\Pi_x(C(x))\geq 1-\gamma$ for $m$-almost every $x$, then
$$
P(G) \geq 1-\gamma .
$$

The probability averages over the draw of $\theta$ from the prior and the
draw of the data from the sampling kernel. No bound for each fixed parameter
value is asserted.

## Proof

Disintegrate the joint law with respect to the data. The probability of $G$
is the integral of $\Pi_x(C(x))$ against $m$. Integrating the assumed
inequality gives the result because $m$ is a probability measure.
